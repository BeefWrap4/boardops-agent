"""LangGraph 诊断状态机核心节点实现（含防幻觉确定性 Verifier 与安全转人工降级节点）。"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from pydantic import ValidationError

from boardops.agent.state import DiagnosisState, StructuredDiagnosis, TraceStep
from boardops.llm.client import LLMGateway, ProviderName
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import (
    BoardScenario,
    aggregate_alarm_storm,
    build_builtin_scenarios,
)
from boardops.tools.fault_tree import (
    BOARD_DEPENDENCY_GRAPH,
    VALID_ROOT_CATEGORIES,
    query_fault_tree,
)
from boardops.tools.register_tools import parse_register_hex

# 合法的根因器件枚举集合（避免模型把 PLL_LMK04828 写成自由文本如 "TI LMK04828"）
VALID_ROOT_DEVICES: tuple[str, ...] = (
    *BOARD_DEPENDENCY_GRAPH.keys(),
    "UNKNOWN_INSUFFICIENT_EVIDENCE",
)

# 匹配 Qwen3 等推理模型可能输出的 <think>...</think> 思考块
THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
HEX_TOKEN_RE = re.compile(r"\b0x[0-9A-Fa-f]{2,8}\b")
CITATION_RE = re.compile(r"\[([^\[\]]+?\.pdf)\s+P\.(\d+)\]")

DIAGNOSIS_SYSTEM_PROMPT = f"""你是资深通信单板与嵌入式故障诊断专家。
请严格基于工具返回的【告警去噪摘要】【寄存器精确位域解码】【单板故障树】【芯片手册片段】输出根因诊断。

硬性防幻觉约束（Verifier 会逐条自动核验，违反将被拦截重试）：
1. 只能输出一个合法 JSON 对象，不要输出任何额外解释文本。
2. root_device 必须严格从以下枚举中选一个：{", ".join(VALID_ROOT_DEVICES)}（不要写芯片厂商品牌全称，必须用标准器件 ID）。
3. root_category 必须严格从以下枚举中选一个：{", ".join(VALID_ROOT_CATEGORIES)}。
4. 严禁编造工具结果和手册片段中未出现的十六进制寄存器值（0x...）。
5. citations 数组与正文中的页码引用，只能引用下方【芯片手册片段】实际提供的 [文件名 P.页码]；若下方未提供芯片手册片段，citations 必须为空数组 []，正文也不要写假页码。
6. 如果 fault_tree_hint.sufficient_evidence 为 false 且无任何异常寄存器快照，必须将 root_device 设为 "UNKNOWN_INSUFFICIENT_EVIDENCE"、root_category 设为 "INSUFFICIENT_EVIDENCE"、confidence 设为 "LOW"、escalate_to_human 设为 true，并给出人工仪器排查步骤。

返回 JSON 必须严格包含以下 8 个字段：
{{
  "root_device": "标准器件 ID 枚举值",
  "root_category": "故障分类枚举值",
  "confidence": "HIGH | MEDIUM | LOW",
  "escalate_to_human": false,
  "root_cause_summary": "一句话核心根因（中文）",
  "evidence_chain": ["因果证据1", "因果证据2"],
  "action_steps": ["排查与修复步骤1", "步骤2"],
  "citations": ["[ti_lmk04828_datasheet.pdf P.48]"]
}}"""


def _append_trace(
    state: DiagnosisState,
    *,
    node: str,
    status: str,
    t0: float,
    summary: str,
) -> list[dict[str, Any]]:
    """追加一条节点执行轨迹（纯函数式返回新列表，符合 LangGraph 状态不可变更新习惯）。"""
    existing = list(state.get("trace") or [])
    step = TraceStep(
        node=node,
        status=status,  # type: ignore[arg-type]
        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        summary=summary,
    )
    existing.append(step.model_dump())
    return existing


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    """容错提取模型返回的 JSON（自动剥离 Qwen3 <think> 标签及 Markdown 代码块围栏）。"""
    cleaned = THINK_TAG_RE.sub("", raw_text).strip()
    fence_match = JSON_FENCE_RE.search(cleaned)
    if fence_match:
        return json.loads(fence_match.group(1))

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    raise ValueError("模型输出中未找到合法 JSON 对象")


def _normalize_hex_set(text: str) -> set[str]:
    """抽取文本中的所有十六进制数并转为标准整数值字符串（避免 0x00000103 与 0x103 误判）。"""
    vals: set[str] = set()
    for token in HEX_TOKEN_RE.findall(text):
        vals.add(hex(int(token, 16)).lower())
    return vals


def build_agent_nodes(
    *,
    scenarios: dict[str, BoardScenario] | None = None,
    rag_engine: HybridRAGv2 | None = None,
    llm_gateway: LLMGateway | None = None,
) -> dict[str, Any]:
    """工厂函数：注入可测试的依赖（场景库 / V2 RAG / LLM 网关），返回 6 个状态机节点函数。"""
    scenario_map = scenarios if scenarios is not None else build_builtin_scenarios()
    llm = llm_gateway or LLMGateway()

    def triage_and_denoise(state: DiagnosisState) -> dict[str, Any]:
        """节点 1（确定性）：拉取场景原始日志，执行告警风暴去噪与首因排序。"""
        t0 = time.perf_counter()
        sid = state["scenario_id"]
        scenario = scenario_map.get(sid)
        if scenario is None:
            raise ValueError(f"未知故障场景: {sid}")

        summary = aggregate_alarm_storm(scenario.events)
        first = summary.first_abnormal_event
        msg = (
            f"原始 {summary.raw_event_count} 条告警收敛为 {summary.unique_cluster_count} 个告警簇"
            f"（降噪 {summary.noise_reduction_pct}%），首现异常: "
            f"{first.device}:{first.alarm_code}"
            if first
            else "未发现异常告警"
        )
        return {
            "scenario_title": scenario.title,
            "alarm_summary": summary.model_dump(mode="json"),
            "retry_count": 0,
            "verification_errors": [],
            "trace": _append_trace(
                state, node="triage_and_denoise", status="ok", t0=t0, summary=msg
            ),
        }

    def inspect_hardware_state(state: DiagnosisState) -> dict[str, Any]:
        """节点 2（确定性工具）：调用寄存器精确位域解析器 + 查询单板故障树。"""
        t0 = time.perf_counter()
        summary = state["alarm_summary"]
        clusters = summary.get("clusters", [])
        first = summary.get("first_abnormal_event") or {}

        decoded_list: list[dict[str, Any]] = []
        primary_anomalies: list[str] = []
        mode_pin_meaning = ""

        for cluster in clusters:
            schema_id = cluster.get("register_schema")
            reg_hex = cluster.get("register_hex")
            if schema_id and reg_hex:
                parsed = parse_register_hex(schema_id, reg_hex)
                parsed_dict = parsed.model_dump(mode="json")
                decoded_list.append(parsed_dict)

                # 记录首因器件的异常位域与 FPGA 启动模式引脚含义
                if cluster.get("device") == first.get("device"):
                    primary_anomalies.extend(parsed.anomalies)
                    for f in parsed.fields:
                        if f.name == "MODE_PINS":
                            mode_pin_meaning = f.meaning

        hint = query_fault_tree(
            primary_device=str(first.get("device", "")),
            primary_alarm_code=str(first.get("alarm_code", "")),
            decoded_anomalies=primary_anomalies,
            mode_pin_meaning=mode_pin_meaning,
        )
        status = "ok" if hint.sufficient_evidence else "warn"
        msg = (
            f"解码 {len(decoded_list)} 个硬件寄存器；命中故障树 [{hint.matched_rule_id}] -> "
            f"怀疑根因={hint.suspected_root_device}/{hint.suspected_category}"
            f"（证据充分={hint.sufficient_evidence}）"
        )
        return {
            "decoded_registers": decoded_list,
            "fault_tree_hint": hint.model_dump(mode="json"),
            "trace": _append_trace(
                state, node="inspect_hardware_state", status=status, t0=t0, summary=msg
            ),
        }

    def retrieve_datasheet(state: DiagnosisState) -> dict[str, Any]:
        """节点 3（V2a 混合 RAG）：按故障树建议的查询词检索芯片手册，获取带页码的权威依据。"""
        t0 = time.perf_counter()
        hint = state.get("fault_tree_hint") or {}
        queries: list[str] = list(hint.get("recommended_datasheet_queries") or [])

        hits_out: list[dict[str, Any]] = []
        seen_pages: set[tuple[str, int]] = set()

        if rag_engine is not None and queries:
            for q in queries[:2]:
                try:
                    hits = rag_engine.retrieve(q, top_k=2, use_reranker=False)
                except (RuntimeError, ValueError, OSError):
                    hits = []
                for h in hits:
                    key = (h.source_file, h.page)
                    if key in seen_pages:
                        continue
                    seen_pages.add(key)
                    hits_out.append(
                        {
                            "source_file": h.source_file,
                            "page": h.page,
                            "section_title": h.section_title,
                            "score": h.score,
                            "excerpt": h.child_text[:900],
                        }
                    )

        msg = (
            f"执行 {len(queries[:2])} 条手册查询，命中 {len(hits_out)} 页权威参考"
            if queries
            else "当前故障类别无需外部手册或证据不足，跳过手册检索"
        )
        return {
            "datasheet_hits": hits_out,
            "trace": _append_trace(
                state, node="retrieve_datasheet", status="ok", t0=t0, summary=msg
            ),
        }

    def synthesize_diagnosis(state: DiagnosisState) -> dict[str, Any]:
        """节点 4（LLM 综合推理）：汇总客观证据链，生成严格结构化的根因诊断 JSON。"""
        t0 = time.perf_counter()
        prev_errors = state.get("verification_errors") or []
        retry_count = int(state.get("retry_count") or 0)

        evidence_bundle = {
            "scenario_title": state.get("scenario_title", ""),
            "alarm_summary": state.get("alarm_summary", {}),
            "decoded_registers": state.get("decoded_registers", []),
            "fault_tree_hint": state.get("fault_tree_hint", {}),
            "datasheet_hits": state.get("datasheet_hits", []),
        }
        prompt = (
            "以下是确定性工具采集并核实过的客观硬件证据（JSON）：\n"
            f"{json.dumps(evidence_bundle, ensure_ascii=False, indent=2)}\n"
        )
        if prev_errors:
            prompt += (
                "\n【重要：上一轮输出未通过防幻觉核验，请针对以下错误逐条修正后重新输出 JSON】\n"
                + "\n".join(f"- {err}" for err in prev_errors)
                + "\n"
            )

        provider: ProviderName | None = state.get("provider")  # type: ignore[assignment]
        resp = llm.generate(
            prompt,
            system_instruction=DIAGNOSIS_SYSTEM_PROMPT,
            provider=provider,
            model=state.get("model"),
            temperature=0.05,
            max_tokens=2048,
            json_mode=True,
            disable_thinking=True,
        )

        parsed_dict: dict[str, Any] | None = None
        parse_err = ""
        try:
            raw_obj = extract_json_payload(resp.text)
            validated = StructuredDiagnosis.model_validate(raw_obj)
            parsed_dict = validated.model_dump()
        except (ValueError, ValidationError) as exc:
            parse_err = f"JSON 结构解析失败: {exc}"

        step_status = "retry" if retry_count > 0 else "ok"
        msg = (
            f"模型 {resp.model} 输出解析成功（Token={resp.total_tokens}, 耗时={resp.latency_ms}ms）"
            if parsed_dict
            else f"模型 {resp.model} 输出解析异常: {parse_err}"
        )
        return {
            "raw_llm_output": resp.text,
            "used_provider": resp.provider,
            "used_model": resp.model,
            "diagnosis": parsed_dict,
            "verification_errors": [parse_err] if parse_err else [],
            "trace": _append_trace(
                state, node="synthesize_diagnosis", status=step_status, t0=t0, summary=msg
            ),
        }

    def verify_diagnosis(state: DiagnosisState) -> dict[str, Any]:
        """节点 5（确定性防幻觉 Verifier）：校验寄存器值溯源、手册页码溯源、枚举合法性与证据不足降级。"""
        t0 = time.perf_counter()
        diag = state.get("diagnosis")
        errors: list[str] = list(state.get("verification_errors") or [])

        if diag is None:
            if not errors:
                errors.append("未能解析出合法的诊断 JSON 结构")
        else:
            # 规则 1：根因器件与故障分类必须在标准枚举内
            if diag.get("root_device") not in VALID_ROOT_DEVICES:
                errors.append(
                    f"非法 root_device='{diag.get('root_device')}'，"
                    f"必须严格为 {list(VALID_ROOT_DEVICES)} 之一"
                )
            if diag.get("root_category") not in VALID_ROOT_CATEGORIES:
                errors.append(
                    f"非法 root_category='{diag.get('root_category')}'，"
                    f"必须为 {list(VALID_ROOT_CATEGORIES)} 之一"
                )

            # 规则 2：十六进制值防幻觉校验（模型提到的所有 0x... 必须出现在客观证据中）
            allowed_evidence_text = json.dumps(
                {
                    "alarm_summary": state.get("alarm_summary", {}),
                    "decoded_registers": state.get("decoded_registers", []),
                    "fault_tree_hint": state.get("fault_tree_hint", {}),
                    "datasheet_hits": state.get("datasheet_hits", []),
                },
                ensure_ascii=False,
            )
            allowed_hex = _normalize_hex_set(allowed_evidence_text)
            claimed_text = " ".join(
                [
                    str(diag.get("root_cause_summary", "")),
                    *map(str, diag.get("evidence_chain", [])),
                    *map(str, diag.get("action_steps", [])),
                ]
            )
            claimed_hex = _normalize_hex_set(claimed_text)
            fabricated_hex = sorted(claimed_hex - allowed_hex)
            if fabricated_hex:
                errors.append(
                    f"检测到疑似编造的十六进制寄存器值 {fabricated_hex}，它们未出现在任何日志或手册证据中"
                )

            # 规则 3：芯片手册页码防幻觉校验（所有 [xxx.pdf P.N] 必须真实存在于本轮 datasheet_hits）
            allowed_citations = {
                (str(h["source_file"]), int(h["page"]))
                for h in (state.get("datasheet_hits") or [])
            }
            citation_blob = " ".join(
                [claimed_text, *map(str, diag.get("citations", []))]
            )
            for fname, page_str in CITATION_RE.findall(citation_blob):
                pair = (fname.strip(), int(page_str))
                if pair not in allowed_citations:
                    errors.append(
                        f"检测到假手册引用 [{pair[0]} P.{pair[1]}]，本轮检索未命中该页"
                    )

            # 规则 4：证据不足防硬编校验
            hint = state.get("fault_tree_hint") or {}
            if not hint.get("sufficient_evidence", True) and (
                diag.get("root_category") != "INSUFFICIENT_EVIDENCE"
                or not diag.get("escalate_to_human", False)
            ):
                errors.append(
                    "当前客观证据不足（sufficient_evidence=false），必须将 "
                    "root_category 设为 INSUFFICIENT_EVIDENCE 且 escalate_to_human=true"
                )

        passed = len(errors) == 0
        next_retry = int(state.get("retry_count") or 0) + (0 if passed else 1)
        status = "ok" if passed else "retry"
        msg = "全部 4 项防幻觉规则核验通过" if passed else f"核验拦截（{len(errors)} 项）: {'; '.join(errors)}"
        return {
            "verified": passed,
            "verification_errors": errors,
            "retry_count": next_retry,
            "trace": _append_trace(
                state, node="verify_diagnosis", status=status, t0=t0, summary=msg
            ),
        }

    def escalate_to_human(state: DiagnosisState) -> dict[str, Any]:
        """节点 6（安全兜底降级）：达到最大重试次数仍未通过核验时，绝不吐出未核实结论，转为确定性人工排查单。"""
        t0 = time.perf_counter()
        hint = state.get("fault_tree_hint") or {}
        decoded = state.get("decoded_registers") or []
        anomalies = [a for reg in decoded for a in reg.get("anomalies", [])]

        fallback_diag = StructuredDiagnosis(
            root_device=str(hint.get("suspected_root_device", "UNKNOWN_INSUFFICIENT_EVIDENCE")),
            root_category=str(hint.get("suspected_category", "INSUFFICIENT_EVIDENCE")),
            confidence="LOW",
            escalate_to_human=True,
            root_cause_summary=(
                "AI 诊断结论多次未通过防幻觉证据核验，已自动安全降级为人工复核。"
                f"确定性故障树初步指向：{hint.get('suspected_root_device')}/{hint.get('suspected_category')}。"
            ),
            evidence_chain=[
                f"异常寄存器位域: {', '.join(anomalies) if anomalies else '无寄存器快照'}",
                f"未通过核验原因: {'; '.join(state.get('verification_errors') or [])}",
            ],
            action_steps=list(hint.get("hardware_check_steps") or ["请使用示波器/JTAG人工复核现场"]),
            citations=[
                f"[{h['source_file']} P.{h['page']}]"
                for h in (state.get("datasheet_hits") or [])
            ],
        )
        return {
            "diagnosis": fallback_diag.model_dump(),
            "verified": False,
            "trace": _append_trace(
                state,
                node="escalate_to_human",
                status="escalated",
                t0=t0,
                summary="达到最大重试上限，已安全降级并输出确定性人工排查单",
            ),
        }

    return {
        "triage_and_denoise": triage_and_denoise,
        "inspect_hardware_state": inspect_hardware_state,
        "retrieve_datasheet": retrieve_datasheet,
        "synthesize_diagnosis": synthesize_diagnosis,
        "verify_diagnosis": verify_diagnosis,
        "escalate_to_human": escalate_to_human,
    }
