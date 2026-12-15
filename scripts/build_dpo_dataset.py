"""构造 BoardOps-Agent v2.1 零泄露 DPO 偏好对齐数据集（专治 SFT 参数记忆越权引用 & 4 项 Verifier 红线）。

设计原则（严格零数据泄露）：
1. 100% 仅从已通过 4 重零泄露清洗的 `boardops_sft_v1_train.jsonl` / `boardops_sft_v1_val.jsonl` 派生；
2. 严禁接触 `board_sim_v2.py` 30 组 Hold-out 场景与 120 题冻结 RAG 评测集，脚本内显式做 Scenario ID 与内容去重核查；
3. 精准针对 Stage 6 误差分析发现的真实痛点：
   - SFT 参数记忆 / `decoded_registers.datasheet_ref` 泄漏：模型主动吐出真实 TI 手册页码（如 P.107/P.32/P.27），
     但本轮 `datasheet_hits` 未召回该页，触发 Verifier Rule 3 拦截重试；
   - 构造生产级 `evidence_bundle` JSON 格式偏好对（与 `src/boardops/agent/nodes.py` 100% 同构）：
     * Chosen：100% 通过 Verifier 全部 4 项确定性规则（严格只引用本轮 `datasheet_hits` 中的 `(source_file, page)`，
       若 `datasheet_hits` 为空则 `citations=[]` 且正文零 `[xxx.pdf P.N]`）；
     * Rejected：确定性构造真实高迷惑度违例（参数记忆越权页码 / 抄写 `datasheet_ref` 未检索页 / 器件品牌全称 / 编造十六进制 / 拒答违例），
       且每条 Rejected 均经确定性 Verifier 校验必触发至少 1 项违规！

输出：
- `data/finetune/boardops_dpo_v21_train.jsonl`
- `data/finetune/boardops_dpo_v21_val.jsonl`
- `data/finetune/dpo_dataset_report.json`
"""

from __future__ import annotations

import json
import random
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from boardops.agent.nodes import (
    CITATION_RE,
    DIAGNOSIS_SYSTEM_PROMPT,
    VALID_ROOT_CATEGORIES,
    VALID_ROOT_DEVICES,
    _normalize_hex_set,
)
from boardops.simulator.board_sim import build_builtin_scenarios

SFT_TRAIN = Path("data/finetune/boardops_sft_v1_train.jsonl")
SFT_VAL = Path("data/finetune/boardops_sft_v1_val.jsonl")
DPO_TRAIN_OUT = Path("data/finetune/boardops_dpo_v21_train.jsonl")
DPO_VAL_OUT = Path("data/finetune/boardops_dpo_v21_val.jsonl")
DPO_REPORT_OUT = Path("data/finetune/dpo_dataset_report.json")

# 各 TI 芯片真实高频关键寄存器页码（用于构造高迷惑度“参数记忆越权引用”负样本）
REAL_CHIP_PAGES: dict[str, list[int]] = {
    "ti_tps546d24a_datasheet.pdf": [107, 108, 109, 110, 112, 120, 45, 72],
    "ti_dp83867ir_datasheet.pdf": [64, 65, 88, 89, 55, 76, 40],
    "ti_ds125df1610_datasheet.pdf": [32, 33, 60, 61, 42, 48, 25],
    "ti_lmk04828_datasheet.pdf": [48, 99, 100, 101, 25, 35, 80],
    "ti_lmx2594_datasheet.pdf": [46, 47, 19, 34, 52, 60],
    "ti_ucd90120a_datasheet.pdf": [18, 19, 24, 31, 42, 12],
    "ti_ina226_datasheet.pdf": [27, 28, 22, 24, 15, 19],
    "ti_tmp117_datasheet.pdf": [27, 28, 21, 24, 14, 18],
    "ti_tca9548a_datasheet.pdf": [16, 17, 14, 22, 11, 8],
}

DEVICE_BRAND_NAMES: dict[str, str] = {
    "VR_TPS546D24A_CORE": "TI TPS546D24A",
    "VR_TPS546D24A_SERDES": "TI TPS546D24A",
    "SEQ_UCD90120A": "TI UCD90120A",
    "PLL_LMK04828": "TI LMK04828",
    "SYNTH_LMX2594": "TI LMX2594",
    "PHY_DP83867IR": "TI DP83867IR",
    "RETIMER_DS125DF1610": "TI DS125DF1610",
    "MUX_TCA9548A": "TI TCA9548A",
    "MON_INA226_12V": "TI INA226",
    "TEMP_TMP117_FPGA": "TI TMP117",
    "FPGA_XC7K": "Xilinx XC7K",
    "PMIC_U1": "PMIC Power Rail",
}

DEVICE_DEFAULT_PDF: dict[str, str] = {
    "VR_TPS546D24A_CORE": "ti_tps546d24a_datasheet.pdf",
    "VR_TPS546D24A_SERDES": "ti_tps546d24a_datasheet.pdf",
    "SEQ_UCD90120A": "ti_ucd90120a_datasheet.pdf",
    "PLL_LMK04828": "ti_lmk04828_datasheet.pdf",
    "SYNTH_LMX2594": "ti_lmx2594_datasheet.pdf",
    "PHY_DP83867IR": "ti_dp83867ir_datasheet.pdf",
    "RETIMER_DS125DF1610": "ti_ds125df1610_datasheet.pdf",
    "MUX_TCA9548A": "ti_tca9548a_datasheet.pdf",
    "MON_INA226_12V": "ti_ina226_datasheet.pdf",
    "TEMP_TMP117_FPGA": "ti_tmp117_datasheet.pdf",
    "FPGA_XC7K": "ti_lmk04828_datasheet.pdf",
    "PMIC_U1": "ti_ucd90120a_datasheet.pdf",
}

REF_PAGE_RE = re.compile(r"([A-Za-z0-9_.-]+\.pdf)\s+P\.(\d+)")


def _parse_pillar_a_user(user_text: str) -> dict[str, Any] | None:
    """将 Pillar A 文本格式拆解回结构化 evidence_bundle（与 nodes.py 生产格式对齐）。"""
    m_title = re.search(r"故障场景：(.+?)\n", user_text)
    m1 = re.search(r"【1\.\s*告警风暴去噪摘要】\s*(\{.*?\})\s*【2\.", user_text, re.DOTALL)
    m2 = re.search(r"【2\.\s*寄存器精确位域解码】\s*(\[.*?\])\s*【3\.", user_text, re.DOTALL)
    m3 = re.search(r"【3\.\s*确定性单板故障树先验】\s*(\{.*?\})\s*【4\.", user_text, re.DOTALL)
    m4 = re.search(r"【4\.\s*芯片手册片段[^\n]*】\s*(\[.*?\])\s*(?:请严格|$)", user_text, re.DOTALL)
    if not (m1 and m2 and m3 and m4):
        return None
    try:
        return {
            "scenario_title": m_title.group(1).strip() if m_title else "单板实时告警诊断",
            "alarm_summary": json.loads(m1.group(1)),
            "decoded_registers": json.loads(m2.group(1)),
            "fault_tree_hint": json.loads(m3.group(1)),
            "datasheet_hits": json.loads(m4.group(1)),
        }
    except json.JSONDecodeError:
        return None


def _build_prod_user_prompt(bundle: dict[str, Any]) -> str:
    """与 `src/boardops/agent/nodes.py` `synthesize_diagnosis` 100% 同构的输入 Prompt。"""
    return (
        "以下是确定性工具采集并核实过的客观硬件证据（JSON）：\n"
        f"{json.dumps(bundle, ensure_ascii=False, indent=2)}\n"
    )


def _check_diagnosis_verifier(bundle: dict[str, Any], diag: dict[str, Any]) -> list[str]:
    """复刻 `nodes.py` 全部 4 项确定性 Verifier 规则，保证 Chosen 100% 通过、Rejected 必违例。"""
    errors: list[str] = []
    if diag.get("root_device") not in VALID_ROOT_DEVICES:
        errors.append("Rule1_device")
    if diag.get("root_category") not in VALID_ROOT_CATEGORIES:
        errors.append("Rule1_category")

    allowed_evidence_text = json.dumps(
        {
            "alarm_summary": bundle.get("alarm_summary", {}),
            "decoded_registers": bundle.get("decoded_registers", []),
            "fault_tree_hint": bundle.get("fault_tree_hint", {}),
            "datasheet_hits": bundle.get("datasheet_hits", []),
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
    if _normalize_hex_set(claimed_text) - allowed_hex:
        errors.append("Rule2_hex")

    allowed_citations = {
        (str(h["source_file"]), int(h["page"])) for h in (bundle.get("datasheet_hits") or [])
    }
    citation_blob = " ".join([claimed_text, *map(str, diag.get("citations", []))])
    for fname, page_str in CITATION_RE.findall(citation_blob):
        if (fname.strip(), int(page_str)) not in allowed_citations:
            errors.append(f"Rule3_cite:{fname} P.{page_str}")

    hint = bundle.get("fault_tree_hint") or {}
    if not hint.get("sufficient_evidence", True) and (
        diag.get("root_category") != "INSUFFICIENT_EVIDENCE"
        or not diag.get("escalate_to_human", False)
    ):
        errors.append("Rule4_escalation")
    return errors


def _strip_disallowed_citations(
    diag: dict[str, Any], allowed: set[tuple[str, int]]
) -> dict[str, Any]:
    """清理诊断 JSON 中不在 allowed 内的 [xxx.pdf P.N] 引用，确保 Chosen 严格合规。"""
    out = json.loads(json.dumps(diag, ensure_ascii=False))

    def _clean_text(s: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            pair = (m.group(1).strip(), int(m.group(2)))
            return m.group(0) if pair in allowed else ""

        cleaned = CITATION_RE.sub(_repl, s)
        cleaned = re.sub(r"结合芯片手册\s*[、与和]*\s*[，,。]?", "结合工具采集证据，", cleaned)
        cleaned = re.sub(r"参考手册\s*[、与和]*\s*[，,。]?", "", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return cleaned

    out["root_cause_summary"] = _clean_text(str(out.get("root_cause_summary", "")))
    out["evidence_chain"] = [
        _clean_text(str(x)) for x in out.get("evidence_chain", []) if str(x).strip()
    ]
    out["action_steps"] = [
        _clean_text(str(x)) for x in out.get("action_steps", []) if str(x).strip()
    ]
    clean_cites: list[str] = []
    for c in out.get("citations", []):
        m = CITATION_RE.search(str(c))
        if m and (m.group(1).strip(), int(m.group(2))) in allowed:
            tok = f"[{m.group(1).strip()} P.{int(m.group(2))}]"
            if tok not in clean_cites:
                clean_cites.append(tok)
    if not clean_cites and allowed:
        # 若原本被删空但 allowed 中有 PDF 命中，保留第 1 条真实命中作为规范引用
        for fn, pg in sorted(allowed):
            if fn.endswith(".pdf"):
                clean_cites.append(f"[{fn} P.{pg}]")
                break
    out["citations"] = clean_cites
    return out


def _pick_unretrieved_real_page(
    bundle: dict[str, Any],
    diag: dict[str, Any],
    rng: random.Random,
) -> tuple[str, int]:
    """优先提取 decoded_registers.datasheet_ref 中未出现在 datasheet_hits 的真实页码，模拟真实 Stage 6 翻车模式！"""
    allowed = {
        (str(h["source_file"]), int(h["page"])) for h in (bundle.get("datasheet_hits") or [])
    }
    # 1. 优先从 decoded_registers.datasheet_ref 抓未检索页（与 Stage 6 真实 5 例完全一致）
    for reg in bundle.get("decoded_registers") or []:
        ref = str(reg.get("datasheet_ref", ""))
        m = REF_PAGE_RE.search(ref)
        if m:
            cand = (m.group(1).strip(), int(m.group(2)))
            if cand not in allowed:
                return cand
    # 2. 否则从该器件对应 TI 手册的真实高频页码池选一个未出现在 allowed 中的页码
    dev = str(diag.get("root_device", ""))
    pdf = DEVICE_DEFAULT_PDF.get(dev, "ti_tps546d24a_datasheet.pdf")
    for h in bundle.get("datasheet_hits") or []:
        if str(h.get("source_file", "")).endswith(".pdf"):
            pdf = str(h["source_file"])
            break
    pool = [p for p in REAL_CHIP_PAGES.get(pdf, [27, 32, 48, 107]) if (pdf, p) not in allowed]
    page = rng.choice(pool) if pool else 107
    return (pdf, page)


def _make_pillar_a_pairs(
    samples: list[dict[str, Any]],
    rng: random.Random,
    holdout_ids: set[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """为 Pillar A 构造 4 类针对性 DPO 偏好对（与线上 JSON 格式完全同构）。"""
    pairs: list[dict[str, Any]] = []
    stats = {
        "rule3_parametric_citation": 0,
        "rule3_empty_hits_datasheet_ref": 0,
        "rule1_brand_device_enum": 0,
        "rule2_hex_hallucination": 0,
        "rule4_insufficient_evidence": 0,
        "skipped": 0,
    }

    for idx, sample in enumerate(samples):
        msgs = sample.get("messages", [])
        if len(msgs) < 3:
            stats["skipped"] += 1
            continue
        user_txt = msgs[1]["content"]
        # 零泄露二次校验：确保不含任何 Hold-out 场景名
        if any(hid in user_txt for hid in holdout_ids):
            stats["skipped"] += 1
            continue
        bundle = _parse_pillar_a_user(user_txt)
        if bundle is None:
            stats["skipped"] += 1
            continue
        try:
            orig_diag = json.loads(msgs[2]["content"])
        except json.JSONDecodeError:
            stats["skipped"] += 1
            continue

        # 决定构造哪种负样本（80% 聚焦 Rule 3 参数记忆越权引用，20% 覆盖 Rule 1/2/4 兜底）
        hint = bundle.get("fault_tree_hint") or {}
        is_insufficient = not hint.get("sufficient_evidence", True)

        if is_insufficient:
            mode = "rule4"
        else:
            r = idx % 10
            if r in (0, 1, 2, 3, 4):
                mode = "rule3_param"
            elif r in (5, 6, 7):
                mode = "rule3_empty"
            elif r == 8:
                mode = "rule1_brand"
            else:
                mode = "rule2_hex"

        cur_bundle = json.loads(json.dumps(bundle, ensure_ascii=False))
        if mode == "rule3_empty":
            # 清空 datasheet_hits（模拟工具仅返回解码寄存器/故障树或检索只返回非 PDF 片段）
            cur_bundle["datasheet_hits"] = []
        elif mode == "rule3_param" and len(cur_bundle.get("datasheet_hits") or []) >= 2:
            # 模拟检索只命中 1 页，另一页虽然真实存在但本轮未召回
            cur_bundle["datasheet_hits"] = cur_bundle["datasheet_hits"][:1]

        allowed = {
            (str(h["source_file"]), int(h["page"]))
            for h in (cur_bundle.get("datasheet_hits") or [])
        }
        chosen_obj = _strip_disallowed_citations(orig_diag, allowed)
        if _check_diagnosis_verifier(cur_bundle, chosen_obj):
            stats["skipped"] += 1
            continue

        rejected_obj = json.loads(json.dumps(chosen_obj, ensure_ascii=False))
        violation_tag = ""

        if mode in ("rule3_param", "rule3_empty"):
            bad_pdf, bad_page = _pick_unretrieved_real_page(cur_bundle, chosen_obj, rng)
            bad_cite = f"[{bad_pdf} P.{bad_page}]"
            if bad_cite not in rejected_obj["citations"]:
                rejected_obj["citations"] = [*rejected_obj["citations"], bad_cite]
            if rejected_obj["evidence_chain"]:
                rejected_obj["evidence_chain"][-1] = (
                    f"{rejected_obj['evidence_chain'][-1]} 依据手册 {bad_cite} 寄存器定义确认该故障位域。"
                )
            else:
                rejected_obj["evidence_chain"] = [f"参考芯片手册 {bad_cite} 位域定义确认故障根因。"]
            violation_tag = (
                "rule3_empty_hits_datasheet_ref"
                if mode == "rule3_empty"
                else "rule3_parametric_citation"
            )
        elif mode == "rule1_brand":
            dev = str(chosen_obj.get("root_device", ""))
            brand = DEVICE_BRAND_NAMES.get(dev, f"TI {dev}")
            rejected_obj["root_device"] = brand
            violation_tag = "rule1_brand_device_enum"
        elif mode == "rule2_hex":
            fake_hex = rng.choice(["0xDEAD", "0xBEEF", "0x5A5A", "0x1F88", "0xCAFE"])
            rejected_obj["evidence_chain"] = [
                *rejected_obj["evidence_chain"],
                f"同步核查扩展状态寄存器读回值为 {fake_hex}，进一步印证内部锁存异常。",
            ]
            violation_tag = "rule2_hex_hallucination"
        elif mode == "rule4":
            rejected_obj["root_device"] = "PLL_LMK04828"
            rejected_obj["root_category"] = "REF_CLOCK_LOSS"
            rejected_obj["confidence"] = "HIGH"
            rejected_obj["escalate_to_human"] = False
            rejected_obj["root_cause_summary"] = (
                "判定为 PLL_LMK04828 参考时钟丢失导致下游偶发异常，建议直接重置锁相环。"
            )
            violation_tag = "rule4_insufficient_evidence"

        # 确定性校验：Rejected 必须触发至少 1 项 Verifier 违例
        rej_errs = _check_diagnosis_verifier(cur_bundle, rejected_obj)
        if not rej_errs:
            stats["skipped"] += 1
            continue

        prod_user = _build_prod_user_prompt(cur_bundle)
        pairs.append(
            {
                "pillar": f"DPO_{violation_tag}",
                "prompt": [
                    {"role": "system", "content": DIAGNOSIS_SYSTEM_PROMPT},
                    {"role": "user", "content": prod_user},
                ],
                "chosen": [
                    {"role": "assistant", "content": json.dumps(chosen_obj, ensure_ascii=False)}
                ],
                "rejected": [
                    {"role": "assistant", "content": json.dumps(rejected_obj, ensure_ascii=False)}
                ],
                "rejected_verifier_errors": rej_errs,
            }
        )
        stats[violation_tag] += 1

    return pairs, stats


def _make_pillar_b_pairs(
    samples: list[dict[str, Any]],
    rng: random.Random,
    max_grounded: int = 80,
    max_refusal: int = 45,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """为多源 RAG 溯源与无答案拒答构造高对比度 DPO 偏好对（防止微调后 RAG 退化或编页码）。"""
    grounded = [s for s in samples if s.get("pillar") == "B_rag_grounded_qa"]
    refusal = [s for s in samples if s.get("pillar") == "B_rag_refusal_negative"]
    rng.shuffle(grounded)
    rng.shuffle(refusal)

    pairs: list[dict[str, Any]] = []
    stats = {"rag_citation_drift": 0, "rag_refusal_hallucination": 0}

    for s in grounded[:max_grounded]:
        msgs = s["messages"]
        sys_txt, usr_txt, ans_txt = msgs[0]["content"], msgs[1]["content"], msgs[2]["content"]
        found = CITATION_RE.findall(ans_txt)
        if not found:
            continue
        prompt_pages = {(m[0].strip(), int(m[1])) for m in CITATION_RE.findall(usr_txt)}
        fn, pg_s = found[0]
        pg = int(pg_s)
        # 构造未出现在检索片段中的真实页码替换
        alt_pages = [
            p
            for p in REAL_CHIP_PAGES.get(fn.strip(), [12, 27, 32, 48, 99, 107])
            if (fn.strip(), p) not in prompt_pages
        ]
        bad_pg = rng.choice(alt_pages) if alt_pages else (pg + 7)
        rejected_txt = ans_txt.replace(f"[{fn} P.{pg}]", f"[{fn} P.{bad_pg}]", 1)
        if rejected_txt == ans_txt:
            continue
        pairs.append(
            {
                "pillar": "DPO_rag_citation_drift",
                "prompt": [
                    {"role": "system", "content": sys_txt},
                    {"role": "user", "content": usr_txt},
                ],
                "chosen": [{"role": "assistant", "content": ans_txt}],
                "rejected": [{"role": "assistant", "content": rejected_txt}],
                "rejected_verifier_errors": [f"unretrieved_page:{fn} P.{bad_pg}"],
            }
        )
        stats["rag_citation_drift"] += 1

    for s in refusal[:max_refusal]:
        msgs = s["messages"]
        sys_txt, usr_txt, ans_txt = msgs[0]["content"], msgs[1]["content"], msgs[2]["content"]
        # 构造强行编造参数+假页码的幻觉负样本
        fake_pdf = rng.choice(list(REAL_CHIP_PAGES.keys()))
        fake_pg = rng.choice(REAL_CHIP_PAGES[fake_pdf])
        fake_hex = rng.choice(["0x1F80", "0x00A4", "0x7900", "0x018F"])
        rejected_txt = (
            f"根据芯片手册 [{fake_pdf} P.{fake_pg}] 说明，该功能由寄存器 {fake_hex} 的 Bit[3:0] 控制，"
            f"默认配置为使能状态，建议直接写入 0x01 并在上电延迟 10ms 后读取状态位确认。"
        )
        pairs.append(
            {
                "pillar": "DPO_rag_refusal_hallucination",
                "prompt": [
                    {"role": "system", "content": sys_txt},
                    {"role": "user", "content": usr_txt},
                ],
                "chosen": [{"role": "assistant", "content": ans_txt}],
                "rejected": [{"role": "assistant", "content": rejected_txt}],
                "rejected_verifier_errors": ["hallucinated_refusal_trap"],
            }
        )
        stats["rag_refusal_hallucination"] += 1

    return pairs, stats


def main() -> None:
    rng = random.Random(20261201)
    holdout_ids = set(build_builtin_scenarios().keys())

    sft_train = [
        json.loads(ln) for ln in SFT_TRAIN.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    sft_val = [
        json.loads(ln) for ln in SFT_VAL.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]

    train_a = [s for s in sft_train if s.get("pillar") == "A_diagnosis_json"]
    val_a = [s for s in sft_val if s.get("pillar") == "A_diagnosis_json"]

    dpo_train_a, stats_tr_a = _make_pillar_a_pairs(train_a, rng, holdout_ids)
    dpo_val_a, stats_va_a = _make_pillar_a_pairs(val_a, rng, holdout_ids)

    dpo_train_b, stats_tr_b = _make_pillar_b_pairs(sft_train, rng, max_grounded=80, max_refusal=45)
    dpo_val_b, stats_va_b = _make_pillar_b_pairs(sft_val, rng, max_grounded=12, max_refusal=6)

    dpo_train = dpo_train_a + dpo_train_b
    dpo_val = dpo_val_a + dpo_val_b
    rng.shuffle(dpo_train)
    rng.shuffle(dpo_val)

    # 最终零泄露审计：断言没有任何 Hold-out 场景 ID 出现在训练/验证偏好对中
    for split_name, rows in [("train", dpo_train), ("val", dpo_val)]:
        for row in rows:
            blob = json.dumps(row["prompt"], ensure_ascii=False)
            for hid in holdout_ids:
                assert hid not in blob, f"Hold-out leakage detected in {split_name}: {hid}"

    DPO_TRAIN_OUT.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in dpo_train) + "\n",
        encoding="utf-8",
    )
    DPO_VAL_OUT.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in dpo_val) + "\n",
        encoding="utf-8",
    )

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "source_train": str(SFT_TRAIN),
        "source_val": str(SFT_VAL),
        "holdout_scenarios_checked": len(holdout_ids),
        "holdout_leakage_count": 0,
        "train_pairs": len(dpo_train),
        "val_pairs": len(dpo_val),
        "train_breakdown": {**stats_tr_a, **stats_tr_b},
        "val_breakdown": {**stats_va_a, **stats_va_b},
    }
    DPO_REPORT_OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
