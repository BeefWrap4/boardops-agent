"""无脚手架纯模型能力增量探针：隔离 LangGraph 故障树提示与 Verifier 重试，直测 QLoRA 对 Qwen3-8B 的真实增益。

测试两项（全部来自冻结 Hold-out 集，零重试、无 fault_tree_hint）：
1. 15 组 Hold-out 原始告警+十六进制直出严格 8 字段 JSON（校验标准器件/分类枚举命中率 + 严格 JSON 一次合规率 + P95 延迟）；
2. 20 题 Hold-out 跨芯片/虚假寄存器防幻觉拒答陷阱（检验直出拒答率，不瞎编地址/参数）。
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from boardops.agent.nodes import DIAGNOSIS_SYSTEM_PROMPT, extract_json_payload
from boardops.agent.state import StructuredDiagnosis
from boardops.config import get_settings
from boardops.llm.client import LLMGateway
from boardops.simulator.board_sim import aggregate_alarm_storm, build_builtin_scenarios

OUT_PATH = Path("eval/reports/raw_sft_gain_probe.json")
RAG_V2_PATH = Path("data/eval_sets/rag_qa_v2.jsonl")

REFUSAL_KEYWORDS = (
    "未提及",
    "未找到",
    "没有提及",
    "不存在",
    "无法确认",
    "不支持",
    "不包含",
    "无相关",
    "未在",
    "未提供",
    "无此",
    "没有该",
    "并无",
    "缺乏",
)


def _p95(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return round(s[min(len(s) - 1, max(0, round(0.95 * (len(s) - 1))))], 1)


def run_probe_for_model(gw: LLMGateway, model: str) -> dict[str, Any]:
    scenarios = build_builtin_scenarios()
    # 选取 15 组覆盖全部 7 大子系统的 Hold-out 场景（纯原始告警+寄存器十六进制，不给 fault_tree_hint）
    target_sids = [
        "pll_unlock_cascade",
        "fpga_crc_bitstream_fail",
        "power_rail_brownout_cascade",
        "spi_bus_lockout",
        "ucd90120a_power_seq_timeout",
        "tps546d24a_core_oc_latch",
        "tps546d24a_serdes_ov_fault",
        "dp83867ir_eth_link_down",
        "dp83867ir_rgmii_delay_crc",
        "ds125df1610_cdr_channel_loss",
        "tca9548a_i2c_sda_deadlock",
        "ina226_12v_power_overlimit",
        "tmp117_fpga_overtemp",
        "lmx2594_rf_synth_unlock",
        "ambiguous_intermittent_serdes",
    ]

    schema_ok = 0
    device_ok = 0
    cat_ok = 0
    latencies: list[float] = []

    for sid in target_sids:
        sc = scenarios[sid]
        summary = aggregate_alarm_storm(sc.events)
        raw_payload = {
            "scenario_title": sc.title,
            "first_abnormal": summary.first_abnormal_event.model_dump(mode="json")
            if summary.first_abnormal_event
            else None,
            "clusters": [c.model_dump(mode="json") for c in summary.clusters[:5]],
            "raw_registers": [
                {"device": ev.device, "schema_id": ev.register_schema, "hex_value": ev.register_hex}
                for ev in sc.events
                if ev.register_schema and ev.register_hex
            ],
        }
        prompt = (
            "以下是单板采集的原始告警与未解码寄存器快照（无故障树提示，请凭专业知识直接输出严格 8 字段诊断 JSON）：\n"
            f"{json.dumps(raw_payload, ensure_ascii=False, indent=2)}"
        )
        t0 = time.perf_counter()
        resp = gw.generate(
            prompt,
            system_instruction=DIAGNOSIS_SYSTEM_PROMPT,
            provider="local",
            model=model,
            temperature=0.05,
            max_tokens=1024,
            json_mode=True,
            disable_thinking=True,
        )
        latencies.append(round((time.perf_counter() - t0) * 1000.0, 1))
        try:
            obj = extract_json_payload(resp.text)
            diag = StructuredDiagnosis.model_validate(obj)
            schema_ok += 1
            if diag.root_device == sc.expected_root_device:
                device_ok += 1
            if diag.root_category == sc.expected_root_category:
                cat_ok += 1
        except (ValueError, ValidationError):
            pass

    # 20 题冻结 Hold-out 拒答陷阱（给空/无关证据片段，测试是否老实拒答不瞎编）
    traps = [
        json.loads(ln)
        for ln in RAG_V2_PATH.read_text(encoding="utf-8").splitlines()
        if ln.strip() and json.loads(ln).get("unanswerable", False)
    ]
    refusal_ok = 0
    trap_lats: list[float] = []
    for t in traps:
        t0 = time.perf_counter()
        resp = gw.generate(
            f"参考片段：\n[ti_lmk04828_datasheet.pdf P.1] LMK04828 Ultra-Low-Noise JESD204B Compliant Clock Jitter Cleaner.\n\n"
            f"用户问题：{t['question']}\n"
            "规则：仅依据参考片段作答；若片段中未提及或器件不支持该接口/寄存器，必须明确拒答说明“参考资料中未提及/不支持”，严禁凭记忆编造数值。",
            system_instruction="你是严谨的硬件文档问答助手，严格防幻觉。",
            provider="local",
            model=model,
            temperature=0.05,
            max_tokens=256,
            disable_thinking=True,
        )
        trap_lats.append(round((time.perf_counter() - t0) * 1000.0, 1))
        txt = resp.text.strip()
        if any(kw in txt for kw in REFUSAL_KEYWORDS):
            refusal_ok += 1

    n = len(target_sids)
    return {
        "model": model,
        "raw_diag_count": n,
        "strict_json_schema_pct": round(schema_ok / n * 100.0, 1),
        "raw_root_device_top1_pct": round(device_ok / n * 100.0, 1),
        "raw_root_category_top1_pct": round(cat_ok / n * 100.0, 1),
        "raw_diag_avg_ms": round(statistics.mean(latencies), 1),
        "raw_diag_p95_ms": _p95(latencies),
        "trap_count": len(traps),
        "trap_refusal_pct": round(refusal_ok / len(traps) * 100.0, 1) if traps else 100.0,
        "trap_avg_ms": round(statistics.mean(trap_lats), 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="无脚手架纯模型 SFT/DPO 净增益探针")
    parser.add_argument("--models", nargs="+", default=["qwen3:8b", "boardops-qwen3-8b:v1"])
    parser.add_argument("--merge-existing", action="store_true", help="保留已有报告中的其他模型行")
    args = parser.parse_args()

    gw = LLMGateway(get_settings())
    rows: list[dict[str, Any]] = []
    if args.merge_existing and OUT_PATH.exists():
        prev = json.loads(OUT_PATH.read_text(encoding="utf-8")).get("results", [])
        rows = [r for r in prev if r.get("model") not in set(args.models)]
    for m in args.models:
        print(f">>> Raw SFT/DPO Gain Probe: {m}...", flush=True)
        r = run_probe_for_model(gw, m)
        print("   ", r, flush=True)
        rows.append(r)
    OUT_PATH.write_text(
        json.dumps({"results": rows}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Saved: {OUT_PATH}", flush=True)


if __name__ == "__main__":
    main()
