"""BoardOps-Agent v2.0 微调前后五方基准对比与防灾难性遗忘评测脚本。

用于在导入 Colab A100 微调导出的 `boardops-qwen3-8b:v1` GGUF 后，在本地 RTX 5090 D 上对最多 5 个模型执行公平评测：
1. qwen3:8b               (Base 未微调 8B)
2. qwen3.5:9b             (新一代 GDN 混合架构未微调对照)
3. boardops-qwen3-8b:v1   (QLoRA 蒸馏微调版 8B)
4. qwen3:30b-a3b          (本地 30B 大模型未微调)
5. gemini-4-hydrogen      (可选云端旗舰对照)

核心指标（覆盖全部 30 组 Hold-out 单板故障场景 + 20 题通用防遗忘回归集）：
- Root Device Top-1 %
- Root Category Top-1 %
- Zero-Retry Verifier Pass %（首次零重试一次通过 4 项防幻觉规则，检验微调后 JSON 遵循与精准度）
- Final Verifier Pass %
- Escalation Accuracy %（4 组证据不足陷阱防瞎编率）
- Avg / P95 诊断耗时 (ms)
- General Anti-Forgetting Score（20 题 Python/Linux/SQL/JSON 通用能力保留率）

运行方式：
    # 导入微调后的 GGUF 到本机 Ollama 后运行：
    uv run --extra agent python eval/run_finetune_ablation.py --models qwen3.5:9b boardops-qwen3-8b:v1 qwen3:30b-a3b
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path
from typing import Any

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.config import get_settings
from boardops.llm.client import LLMGateway, ProviderName
from boardops.rag.baseline import create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import build_builtin_scenarios

FORGETTING_PATH = Path("data/eval_sets/general_forgetting_eval_20q.jsonl")
DEFAULT_OUT = Path("eval/reports/finetune_ablation_report.json")


def _p95(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return round(s[min(len(s) - 1, max(0, round(0.95 * (len(s) - 1))))], 1)


def evaluate_model_on_30_scenarios(
    agent: BoardDiagnosisAgent,
    *,
    provider: ProviderName,
    model_name: str,
    scenario_ids: list[str],
    scenarios: dict[str, Any],
) -> dict[str, Any]:
    """在 30 组 Hold-out 故障场景上评测单个模型。"""
    dev_ok = 0
    cat_ok = 0
    zero_retry_pass = 0
    final_pass = 0
    esc_total = 0
    esc_ok = 0
    latencies: list[float] = []
    details: list[dict[str, Any]] = []

    for sid in scenario_ids:
        sc = scenarios[sid]
        report = agent.diagnose(sid, provider=provider, model=model_name, max_retries=2)
        d = report.diagnosis
        d_ok = d.root_device == sc.expected_root_device
        c_ok = d.root_category == sc.expected_root_category
        zr_ok = report.verified and report.retry_count == 0

        dev_ok += int(d_ok)
        cat_ok += int(c_ok)
        zero_retry_pass += int(zr_ok)
        final_pass += int(report.verified)
        if sc.expect_human_escalation:
            esc_total += 1
            esc_ok += int(d.escalate_to_human and d.root_category == "INSUFFICIENT_EVIDENCE")
        latencies.append(report.total_latency_ms)
        details.append(
            {
                "scenario_id": sid,
                "predicted_device": d.root_device,
                "expected_device": sc.expected_root_device,
                "device_ok": d_ok,
                "predicted_category": d.root_category,
                "expected_category": sc.expected_root_category,
                "category_ok": c_ok,
                "verified": report.verified,
                "retry_count": report.retry_count,
                "latency_ms": report.total_latency_ms,
            }
        )

    n = len(scenario_ids)
    return {
        "provider": provider,
        "model": model_name,
        "scenario_count": n,
        "root_device_top1_pct": round(dev_ok / n * 100.0, 2),
        "root_category_top1_pct": round(cat_ok / n * 100.0, 2),
        "zero_retry_verifier_pass_pct": round(zero_retry_pass / n * 100.0, 2),
        "final_verifier_pass_pct": round(final_pass / n * 100.0, 2),
        "escalation_accuracy_pct": round(esc_ok / esc_total * 100.0, 2) if esc_total else 100.0,
        "avg_latency_ms": round(statistics.mean(latencies), 1),
        "p95_latency_ms": _p95(latencies),
        "details": details,
    }


def evaluate_general_forgetting(
    gw: LLMGateway,
    *,
    provider: ProviderName,
    model_name: str,
    use_decision_judge: bool = True,
) -> dict[str, Any]:
    """在 20 题通用中文软件工程评测集上验证微调后是否出现灾难性遗忘。"""
    if not FORGETTING_PATH.exists():
        return {"evaluated": 0, "avg_quality_prob": None}
    items = [
        json.loads(line)
        for line in FORGETTING_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    probs: list[float] = []
    non_empty = 0
    t0 = time.perf_counter()
    for it in items:
        resp = gw.generate(
            it["question"],
            system_instruction="你是资深软件与系统工程师，请简洁准确地用中文回答。",
            provider=provider,
            model=model_name,
            temperature=0.1,
            max_tokens=512,
            disable_thinking=True,
        )
        ans = resp.text.strip()
        if len(ans) >= 20:
            non_empty += 1
        if use_decision_judge and gw.settings.gemini_api_key:
            scores = gw.evaluate_binary_criteria(
                f"问题：{it['question']}\n参考答案：{it['reference_answer']}\n模型回答：{ans}",
                {"accurate": "模型回答在技术上是否准确、清晰且无明显幻觉或乱码？"},
            )
            if scores:
                probs.append(scores[0].probability_yes)
    return {
        "evaluated": len(items),
        "non_empty_rate_pct": round(non_empty / len(items) * 100.0, 1) if items else 0.0,
        "avg_decision_accuracy_prob": round(statistics.mean(probs), 4) if probs else None,
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="BoardOps v2.0 微调前后五方基准与防遗忘评测")
    parser.add_argument(
        "--models",
        nargs="+",
        default=["qwen3.5:9b", "qwen3:30b-a3b"],
        help="待评测本地 Ollama 模型名列表（导入微调模型后加入 boardops-qwen3-8b:v1 和 qwen3:8b）",
    )
    parser.add_argument(
        "--include-cloud", action="store_true", help="是否同时评测云端 gemini-4-hydrogen"
    )
    parser.add_argument(
        "--limit", type=int, default=30, help="评测场景数（默认全量 30 组 Hold-out）"
    )
    parser.add_argument("--skip-forgetting", action="store_true", help="跳过 20 题防遗忘测试")
    parser.add_argument(
        "--merge-from", type=Path, default=None, help="合并已有评测结果 JSON，避免重复跑基线模型"
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    settings = get_settings()
    scenarios = build_builtin_scenarios()
    scenario_ids = list(scenarios.keys())[: args.limit]
    qc, qm = create_qdrant_client(settings)
    try:
        rag = HybridRAGv2(settings, qdrant_client=qc, qdrant_mode=qm)
        gw = LLMGateway(settings)
        agent = BoardDiagnosisAgent(scenarios=scenarios, rag_engine=rag, llm_gateway=gw)

        targets: list[tuple[ProviderName, str]] = [("local", m) for m in args.models]
        if args.include_cloud and settings.gemini_api_key:
            targets.append(("gemini", settings.gemini_model))

        results: list[dict[str, Any]] = []
        if args.merge_from and args.merge_from.exists():
            prev = json.loads(args.merge_from.read_text(encoding="utf-8"))
            existing_models = {m for _, m in targets}
            for item in prev.get("models", []):
                if item.get("model") not in existing_models:
                    results.append(item)

        args.output.parent.mkdir(parents=True, exist_ok=True)
        for prov, mname in targets:
            print(
                f"\n>>> 正在评测 [{prov}] {mname}（{len(scenario_ids)} 组 Hold-out 故障场景）...",
                flush=True,
            )
            res = evaluate_model_on_30_scenarios(
                agent,
                provider=prov,
                model_name=mname,
                scenario_ids=scenario_ids,
                scenarios=scenarios,
            )
            if not args.skip_forgetting:
                res["general_forgetting"] = evaluate_general_forgetting(
                    gw, provider=prov, model_name=mname
                )
            results.append(res)
            print(
                f"    Device={res['root_device_top1_pct']}% | Cat={res['root_category_top1_pct']}% | "
                f"ZeroRetry={res['zero_retry_verifier_pass_pct']}% | Verifier={res['final_verifier_pass_pct']}% | "
                f"Esc={res['escalation_accuracy_pct']}% | P95={res['p95_latency_ms']}ms | "
                f"Forget={res.get('general_forgetting', {}).get('avg_decision_accuracy_prob')}",
                flush=True,
            )
            args.output.write_text(
                json.dumps(
                    {"scenario_count": len(scenario_ids), "models": results},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

        print(f"\n五方微调对比报告已保存至: {args.output}", flush=True)
    finally:
        qc.close()


if __name__ == "__main__":
    main()
