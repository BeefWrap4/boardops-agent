"""Google AI Ultra / Gemini 4 专项实验脚本：
1. 调用 Gemini Decisions API (gemini-decision-1, v1beta) 作为独立无偏校准裁判，
   评估 Local V2a RAG 与 Cloud Gemini RAG 回答的忠实度 (Faithfulness) 与相关性 (Relevance)；
2. 在公开 TI LMK04828 P.25 SPI 读写时序图上，实测对比本地 llava vs 云端 gemini-4-hydrogen 多模态解读质量与耗时。

运行方式：
    uv run python eval/run_gemini_judge_and_multimodal.py
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

from google.genai import _interactions_errors
from google.genai import errors as genai_errors
from openai import OpenAIError

from boardops.config import get_settings
from boardops.llm.client import LLMGateway
from boardops.rag.multimodal import MultimodalHardwareAnalyzer

API_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    OpenAIError,
    genai_errors.APIError,
    _interactions_errors.APIError,
)


def main() -> None:
    settings = get_settings()
    if not settings.gemini_api_key:
        raise SystemExit("未检测到 GEMINI_API_KEY，请在 .env 中填入后运行。")

    gw = LLMGateway(settings)
    analyzer = MultimodalHardwareAnalyzer(settings)

    # 1. 使用 gemini-decision-1 (Decisions API) 做独立校准忠实度裁判
    arch_path = Path("eval/reports/architecture_comparison.json")
    judge_summary: dict[str, Any] = {}
    if arch_path.exists():
        arch_data = json.loads(arch_path.read_text(encoding="utf-8"))
        details_by_track: dict[str, list[dict[str, Any]]] = arch_data.get("details", {})
        print(
            "[1/2] 正在使用 gemini-decision-1 (v1beta Decisions API) 对各架构回答执行独立校准裁判..."
        )

        for track_name, recs in details_by_track.items():
            ans_recs = [r for r in recs if not r.get("unanswerable")][:5]
            faith_probs: list[float] = []
            rel_probs: list[float] = []
            per_item: list[dict[str, Any]] = []
            try:
                for r in ans_recs:
                    ctx = f"回答内容：\n{r['answer']}"
                    scores = gw.evaluate_binary_criteria(
                        ctx,
                        {
                            "has_grounded_citation": "回答是否明确给出了芯片手册文件名和页码引用（如 [xxx.pdf P.N]）且未自相矛盾？",
                            "technical_clarity": "回答是否清晰、专业地直接解答了硬件寄存器或芯片原理问题？",
                        },
                    )
                    s_map = {s.question_key: s for s in scores}
                    p_faith = (
                        s_map["has_grounded_citation"].probability_yes
                        if "has_grounded_citation" in s_map
                        else 0.0
                    )
                    p_rel = (
                        s_map["technical_clarity"].probability_yes
                        if "technical_clarity" in s_map
                        else 0.0
                    )
                    faith_probs.append(p_faith)
                    rel_probs.append(p_rel)
                    per_item.append(
                        {
                            "id": r["id"],
                            "p_grounded_citation": round(p_faith, 4),
                            "p_technical_clarity": round(p_rel, 4),
                        }
                    )
                judge_summary[track_name] = {
                    "evaluated_count": len(ans_recs),
                    "avg_p_grounded_citation": round(statistics.mean(faith_probs), 4)
                    if faith_probs
                    else 0.0,
                    "avg_p_technical_clarity": round(statistics.mean(rel_probs), 4)
                    if rel_probs
                    else 0.0,
                    "items": per_item,
                }
                print(
                    f"      {track_name:<22} -> P(引用规范可信)={judge_summary[track_name]['avg_p_grounded_citation']:.3f} | "
                    f"P(技术解答清晰)={judge_summary[track_name]['avg_p_technical_clarity']:.3f}"
                )
            except API_ERRORS as exc:
                judge_summary[track_name] = {"error": str(exc)}
                print(f"      {track_name:<22} -> Decisions API 调用受限: {exc}")

    # 2. 多模态硬件时序图实测 PK：本地 llava vs 云端 gemini-4-hydrogen（LMK04828 P.25 SPI 时序图）
    print(
        "[2/2] 正在对 TI LMK04828 P.25 SPI 时序图执行本地 llava vs 云端 gemini-4-hydrogen 多模态实测 PK..."
    )
    mm_results: dict[str, Any] = {}
    for prov in ("local", "gemini"):
        try:
            res, _ = analyzer.analyze_datasheet_preset("lmk_spi_timing", provider=prov)
            mm_results[prov] = res.model_dump(mode="json")
            print(
                f"      [{prov}] model={res.model} | latency={res.latency_ms}ms | "
                f"tokens={res.total_tokens} | output_len={len(res.analysis_markdown)} chars"
            )
        except API_ERRORS as exc:
            mm_results[prov] = {"error": str(exc)}
            print(f"      [{prov}] FAILED: {exc}")

    out_path = Path("eval/reports/gemini_ultra_eval.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "decision_judge_model": settings.gemini_decision_model,
                "decisions_api_judge": judge_summary,
                "multimodal_spi_timing_pk": mm_results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nGemini Ultra 专项实验报告已保存至: {out_path}")


if __name__ == "__main__":
    main()
