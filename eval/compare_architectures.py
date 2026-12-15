"""第 4 周终极架构选型对照脚本：Local V2a RAG vs Cloud Gemini RAG vs Gemini Long-Context。

设计目的（回答 2026 年 AI 应用岗最高频架构面试题）：
“大模型上下文已经支持 1M Token，直接把整本芯片手册丢进去（Long-Context）不就行了吗？为什么还要做 RAG？”

本脚本在同一套黄金评测集（data/eval_sets/rag_qa_v1.jsonl）上对比三条架构路线：
1. Local V2a RAG       : RTX 5090 D 本地 Qdrant + BM25 + 自适应 RRF + qwen3:30b-a3b（零数据出域）
2. Cloud Gemini RAG    : 本地 V2a 检索出高信噪比父页 + Gemini 4 Hydrogen 生成（低 Token 成本）
3. Gemini Long-Context : 零切片！直接将整本公开英文 PDF 作为 DocumentContent 喂给 Gemini 4 Hydrogen（百万上下文直出）

运行方式：
    # 仅跑本地 V2a 端到端完整生成评测（含 4 题无答案拒答率，零 API Key 可跑）
    uv run python eval/compare_architectures.py --tracks local_rag

    # 填入 .env 的 GEMINI_API_KEY 后，一键跑全三路对比 + Gemini Decision 1 校准裁判
    uv run python eval/compare_architectures.py --tracks all --limit 8
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import statistics
import time
from pathlib import Path
from typing import Any

from google import genai
from google.genai import _interactions_errors
from google.genai import errors as genai_errors

from boardops.config import get_settings
from boardops.llm.client import extract_interaction_text
from boardops.rag.baseline import RAG_SYSTEM_PROMPT, create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2

REFUSAL_MARKERS = (
    "未找到相关依据",
    "未提供",
    "没有提及",
    "未包含",
    "无法从",
    "手册中未",
    "not found",
    "not mentioned",
)
CITATION_PATTERN = re.compile(r"\[[^\]]+P\.\d+\]")


def load_eval_items(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                items.append(json.loads(line))
    if limit is not None and limit > 0:
        # 抽样时同时保留可答题与无答案拒答题，保证指标均衡
        ans_items = [x for x in items if not x.get("unanswerable")]
        unans_items = [x for x in items if x.get("unanswerable")]
        keep_unans = min(len(unans_items), max(1, limit // 4))
        keep_ans = max(1, limit - keep_unans)
        return ans_items[:keep_ans] + unans_items[:keep_unans]
    return items


def _score_answer(item: dict[str, Any], answer_text: str) -> dict[str, Any]:
    ans_lower = answer_text.lower()
    if item.get("unanswerable", False):
        refused = any(m.lower() in ans_lower for m in REFUSAL_MARKERS)
        return {"refused_correctly": refused}

    kws: list[str] = list(item.get("expected_keywords") or [])
    matched = sum(1 for kw in kws if kw.lower() in ans_lower)
    kw_rate = round((matched / len(kws)), 3) if kws else 1.0
    has_cite = bool(CITATION_PATTERN.search(answer_text))
    return {"keyword_hit_rate": kw_rate, "has_citation": has_cite}


def _summarize_track(
    track_name: str,
    privacy: str,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    ans_recs = [r for r in records if not r["unanswerable"]]
    unans_recs = [r for r in records if r["unanswerable"]]
    latencies = [r["latency_ms"] for r in records]
    tokens = [r["total_tokens"] for r in records]
    lat_sorted = sorted(latencies)
    p95 = (
        lat_sorted[min(len(lat_sorted) - 1, round(0.95 * (len(lat_sorted) - 1)))]
        if lat_sorted
        else 0.0
    )

    return {
        "track": track_name,
        "data_privacy": privacy,
        "question_count": len(records),
        "avg_keyword_hit_pct": round(
            statistics.mean(r["keyword_hit_rate"] for r in ans_recs) * 100.0, 2
        )
        if ans_recs
        else 0.0,
        "citation_compliance_pct": round(
            (sum(1 for r in ans_recs if r["has_citation"]) / len(ans_recs)) * 100.0, 2
        )
        if ans_recs
        else 0.0,
        "unanswerable_refusal_pct": round(
            (sum(1 for r in unans_recs if r["refused_correctly"]) / len(unans_recs)) * 100.0, 2
        )
        if unans_recs
        else 100.0,
        "avg_latency_ms": round(statistics.mean(latencies), 1) if latencies else 0.0,
        "p95_latency_ms": round(p95, 1),
        "avg_tokens_per_query": round(statistics.mean(tokens), 1) if tokens else 0.0,
    }


def run_gemini_long_context_track(
    items: list[dict[str, Any]],
    datasheets_dir: Path,
    api_key: str,
    model: str,
) -> list[dict[str, Any]]:
    """纯长上下文直出对照：零切片，直接将公开英文 PDF 以 DocumentContent 送入 Gemini 4。"""
    client = genai.Client(api_key=api_key, http_options={"timeout": 120_000})
    pdf_b64_cache: dict[str, str] = {}

    def _get_pdf_b64(fname: str) -> str:
        if fname not in pdf_b64_cache:
            raw = (datasheets_dir / fname).read_bytes()
            pdf_b64_cache[fname] = base64.b64encode(raw).decode("ascii")
        return pdf_b64_cache[fname]

    records: list[dict[str, Any]] = []
    for item in items:
        # 确定目标手册（无答案题默认加载问题中提及的芯片手册）
        target_pdf = item.get("expected_file") or (
            "ti_lmx2594_datasheet.pdf"
            if "lmx2594" in item["question"].lower()
            else "ti_lmk04828_datasheet.pdf"
        )
        pdf_b64 = _get_pdf_b64(target_pdf)
        gen_cfg: dict[str, Any] = {"temperature": 0.1, "max_output_tokens": 4096}
        if model.startswith("gemini-4"):
            gen_cfg["thinking_level"] = "low"
        t0 = time.perf_counter()
        interaction = None
        for attempt in range(3):
            try:
                interaction = client.interactions.create(
                    model=model,
                    system_instruction=RAG_SYSTEM_PROMPT,
                    input=[
                        {"type": "document", "data": pdf_b64, "mime_type": "application/pdf"},
                        {
                            "type": "text",
                            "text": f"手册文件名：{target_pdf}\n用户问题：{item['question']}\n请严格带页码引用作答：",
                        },
                    ],
                    store=False,
                    generation_config=gen_cfg,
                )
                break
            except _interactions_errors.APIStatusError as exc:
                if getattr(exc, "status_code", 0) in (429, 503) and attempt < 2:
                    time.sleep(4.0 * (attempt + 1))
                    continue
                raise
        assert interaction is not None
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ans_text = extract_interaction_text(interaction)
        usage = interaction.usage
        rec = {
            "id": item["id"],
            "unanswerable": bool(item.get("unanswerable", False)),
            "latency_ms": elapsed_ms,
            "total_tokens": getattr(usage, "total_tokens", 0) or 0,
            "answer": ans_text,
            **_score_answer(item, ans_text),
        }
        records.append(rec)
    return records


def main() -> None:
    parser = argparse.ArgumentParser(
        description="三路架构选型对照评测（Local RAG / Cloud RAG / Long-Context）"
    )
    parser.add_argument(
        "--tracks",
        choices=["local_rag", "all"],
        default="local_rag",
        help="local_rag=纯离线跑本地 V2a RAG；all=含 Gemini 云端 RAG 与整本 PDF Long-Context 对照",
    )
    parser.add_argument("--eval-file", type=Path, default=Path("data/eval_sets/rag_qa_v1.jsonl"))
    parser.add_argument("--limit", type=int, default=8, help="评测抽样题数（0 表示全量 20 题）")
    parser.add_argument(
        "--output", type=Path, default=Path("eval/reports/architecture_comparison.json")
    )
    args = parser.parse_args()

    settings = get_settings()
    items = load_eval_items(args.eval_file, limit=args.limit or None)
    qdrant_client, qdrant_mode = create_qdrant_client(settings)

    summaries: list[dict[str, Any]] = []
    all_details: dict[str, list[dict[str, Any]]] = {}

    try:
        rag_v2 = HybridRAGv2(settings, qdrant_client=qdrant_client, qdrant_mode=qdrant_mode)

        # 路线 1：本地 RTX 5090 D 私有化 V2a RAG
        print(f">>> [Track 1] Local V2a RAG ({settings.local_llm_model}) | {len(items)} 题...")
        local_recs: list[dict[str, Any]] = []
        for item in items:
            ans = rag_v2.query(
                item["question"],
                top_k=5,
                use_reranker=False,
                use_cache=False,
                provider="local",
            )
            rec = {
                "id": item["id"],
                "unanswerable": bool(item.get("unanswerable", False)),
                "latency_ms": round(ans.retrieve_ms + ans.generate_ms, 2),
                "total_tokens": ans.total_tokens,
                "answer": ans.answer,
                **_score_answer(item, ans.answer),
            }
            local_recs.append(rec)
        all_details["local_v2a_rag"] = local_recs
        summaries.append(
            _summarize_track(
                f"Local V2a RAG ({settings.local_llm_model})", "100% 本地不出域", local_recs
            )
        )

        if args.tracks == "all":
            if not settings.gemini_api_key:
                print(
                    "[提示] 未配置 GEMINI_API_KEY，跳过 Cloud Gemini RAG 与 Gemini Long-Context 路线。"
                )
            else:
                try:
                    # 路线 2：云端 Gemini 4 RAG
                    print(
                        f">>> [Track 2] Cloud Gemini RAG ({settings.gemini_model}) | {len(items)} 题..."
                    )
                    cloud_rag_recs: list[dict[str, Any]] = []
                    for item in items:
                        ans = rag_v2.query(
                            item["question"],
                            top_k=5,
                            use_reranker=False,
                            use_cache=False,
                            provider="gemini",
                        )
                        rec = {
                            "id": item["id"],
                            "unanswerable": bool(item.get("unanswerable", False)),
                            "latency_ms": round(ans.retrieve_ms + ans.generate_ms, 2),
                            "total_tokens": ans.total_tokens,
                            "answer": ans.answer,
                            **_score_answer(item, ans.answer),
                        }
                        cloud_rag_recs.append(rec)
                    all_details["cloud_gemini_rag"] = cloud_rag_recs
                    summaries.append(
                        _summarize_track(
                            f"Cloud Gemini RAG ({settings.gemini_model})",
                            "仅发送命中片段",
                            cloud_rag_recs,
                        )
                    )

                    # 路线 3：Gemini 整本 PDF Long-Context 零切片对照
                    print(
                        f">>> [Track 3] Gemini Long-Context PDF ({settings.gemini_model}) | {len(items)} 题..."
                    )
                    lc_recs = run_gemini_long_context_track(
                        items,
                        settings.datasheets_dir,
                        settings.gemini_api_key,
                        settings.gemini_model,
                    )
                    all_details["gemini_long_context"] = lc_recs
                    summaries.append(
                        _summarize_track(
                            f"Gemini Long-Context ({settings.gemini_model})",
                            "整本公开 PDF 上云",
                            lc_recs,
                        )
                    )
                except (genai_errors.APIError, _interactions_errors.APIError) as exc:
                    print(f"[警告] 云端 Gemini 轨道调用失败（将保留本地 V2a 结果）: {exc}")

        print("\n================ 架构选型实测对比总表 ================")
        print(
            f"{'架构路线':<38} | {'关键词命中':>8} | {'引用规范':>8} | {'拒答率':>7} | {'Avg耗时(ms)':>11} | {'Avg Token':>10}"
        )
        print("-" * 102)
        for s in summaries:
            print(
                f"{s['track']:<38} | {s['avg_keyword_hit_pct']:>7.1f}% | "
                f"{s['citation_compliance_pct']:>7.1f}% | {s['unanswerable_refusal_pct']:>6.1f}% | "
                f"{s['avg_latency_ms']:>11.1f} | {s['avg_tokens_per_query']:>10.1f}"
            )

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(
                {"summaries": summaries, "details": all_details}, ensure_ascii=False, indent=2
            ),
            encoding="utf-8",
        )
        print(f"\n架构对比结果已保存至: {args.output}")
    finally:
        qdrant_client.close()


if __name__ == "__main__":
    main()
