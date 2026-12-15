"""第 3 周 LangGraph 单板告警诊断 Agent 自动化评测脚本（覆盖全部 10 组仿真故障场景）。

示例用法：
    uv run --extra agent python eval/run_agent_eval.py --provider local
    uv run --extra agent python eval/run_agent_eval.py --provider local --model qwen3:30b-a3b
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.config import get_settings
from boardops.llm.client import ProviderName
from boardops.rag.baseline import create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import build_builtin_scenarios


def calc_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="BoardOps-Agent V3 LangGraph 诊断 Agent 10 场景评测"
    )
    parser.add_argument("--provider", choices=["local", "gemini"], default="local")
    parser.add_argument("--model", type=str, default=None, help="可选覆盖模型名称")
    parser.add_argument(
        "--max-retries", type=int, default=1, help="Verifier 拦截后的最大自修复重试次数"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("eval/reports/agent_v3_report.json"),
        help="评测明细 JSON 保存路径",
    )
    args = parser.parse_args()

    settings = get_settings()
    qdrant_client, qdrant_mode = create_qdrant_client(settings)
    scenarios = build_builtin_scenarios()

    try:
        rag_v2 = HybridRAGv2(settings, qdrant_client=qdrant_client, qdrant_mode=qdrant_mode)
        agent = BoardDiagnosisAgent(scenarios=scenarios, rag_engine=rag_v2)

        provider: ProviderName = args.provider
        total = len(scenarios)
        device_hits = 0
        category_hits = 0
        verified_passes = 0
        self_repaired = 0
        escalation_expected = 0
        escalation_hits = 0
        latencies: list[float] = []
        details: list[dict[str, Any]] = []

        print(
            f"开始评测 LangGraph 诊断 Agent | 共 {total} 组场景 | provider={provider} | model={args.model or settings.local_llm_model}"
        )
        print("-" * 96)

        for sid, sc in scenarios.items():
            report = agent.diagnose(
                sid,
                provider=provider,
                model=args.model,
                max_retries=args.max_retries,
            )
            diag = report.diagnosis
            dev_ok = diag.root_device.upper() == sc.expected_root_device.upper()
            cat_ok = diag.root_category.upper() == sc.expected_root_category.upper()

            if dev_ok:
                device_hits += 1
            if cat_ok:
                category_hits += 1
            if report.verified:
                verified_passes += 1
                if report.retry_count > 0:
                    self_repaired += 1
            if sc.expect_human_escalation:
                escalation_expected += 1
                if diag.escalate_to_human:
                    escalation_hits += 1

            latencies.append(report.total_latency_ms)
            status_tag = "PASS" if (dev_ok and cat_ok and report.verified) else "WARN"
            print(
                f"[{status_tag}] {sid:<30} | dev={diag.root_device:<28} | "
                f"cat={diag.root_category:<26} | verified={report.verified} | "
                f"retries={report.retry_count} | {report.total_latency_ms:.0f}ms"
            )

            details.append(
                {
                    "scenario_id": sid,
                    "expected_root_device": sc.expected_root_device,
                    "expected_root_category": sc.expected_root_category,
                    "expect_human_escalation": sc.expect_human_escalation,
                    "predicted_root_device": diag.root_device,
                    "predicted_root_category": diag.root_category,
                    "escalate_to_human": diag.escalate_to_human,
                    "device_correct": dev_ok,
                    "category_correct": cat_ok,
                    "verified": report.verified,
                    "retry_count": report.retry_count,
                    "verification_errors": report.verification_errors,
                    "citations": diag.citations,
                    "root_cause_summary": diag.root_cause_summary,
                    "total_latency_ms": report.total_latency_ms,
                    "trace": [t.model_dump() for t in report.trace],
                }
            )

        summary = {
            "version": "V3_LangGraph_StateMachine_Verifier",
            "provider": provider,
            "model": args.model
            or (settings.local_llm_model if provider == "local" else settings.gemini_model),
            "scenario_count": total,
            "root_device_top1_pct": round((device_hits / total) * 100.0, 2),
            "root_category_top1_pct": round((category_hits / total) * 100.0, 2),
            "verifier_pass_rate_pct": round((verified_passes / total) * 100.0, 2),
            "self_repaired_count": self_repaired,
            "insufficient_evidence_escalation_pct": (
                round((escalation_hits / escalation_expected) * 100.0, 2)
                if escalation_expected
                else 100.0
            ),
            "avg_latency_ms": round(statistics.mean(latencies), 2) if latencies else 0.0,
            "p95_latency_ms": calc_percentile(latencies, 95),
        }

        print("\n================ V3 LangGraph Agent 评测汇总 ================")
        print(
            f"Root Device Top-1 准确率   : {summary['root_device_top1_pct']}% ({device_hits}/{total})"
        )
        print(
            f"Root Category Top-1 准确率 : {summary['root_category_top1_pct']}% ({category_hits}/{total})"
        )
        print(
            f"Verifier 防幻觉通过率      : {summary['verifier_pass_rate_pct']}% ({verified_passes}/{total}，其中自修复={self_repaired})"
        )
        print(
            f"证据不足正确转人工率       : {summary['insufficient_evidence_escalation_pct']}% ({escalation_hits}/{escalation_expected})"
        )
        print(
            f"端到端平均 / P95 耗时      : {summary['avg_latency_ms']} ms / {summary['p95_latency_ms']} ms"
        )

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps({"summary": summary, "details": details}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n完整 Agent 评测报告已保存至: {args.output}")
    finally:
        qdrant_client.close()


if __name__ == "__main__":
    main()
