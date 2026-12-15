"""RAG 自动化评测与消融对比脚本（支持 V1 Baseline / V2a 混合检索无重排 / V2b 混合检索+BGE精排）。

示例用法：
    # 1. 仅跑 V1 基线检索
    uv run python eval/run_rag_eval.py --version v1 --mode retrieve

    # 2. V2 入库并执行 V1 vs V2a vs V2b 三路消融对比（推荐！）
    uv run python eval/run_rag_eval.py --version compare --ingest-v2 --mode retrieve

    # 3. 跑完整端到端（含本地 LLM 生成 + 无答案拒答率）
    uv run python eval/run_rag_eval.py --version v2 --mode full --provider local
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from boardops.config import get_settings
from boardops.llm.client import ProviderName
from boardops.rag.baseline import BaselineRAG, create_qdrant_client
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


def load_eval_set(path: Path) -> list[dict[str, Any]]:
    """读取 JSONL 格式的黄金评测集。"""
    items: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                items.append(json.loads(line))
    return items


def calc_percentile(values: list[float], pct: float) -> float:
    """计算百分位延迟（如 P95）。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def evaluate_single_engine(
    label: str,
    engine: BaselineRAG | HybridRAGv2,
    items: list[dict[str, Any]],
    *,
    mode: str,
    top_k: int,
    use_reranker: bool,
    provider: ProviderName | None,
    model: str | None,
) -> dict[str, Any]:
    """对单个 RAG 配置执行完整指标评测并返回汇总与明细。"""
    answerable_total = 0
    page_hits = 0
    doc_hits = 0
    reciprocal_ranks: list[float] = []
    retrieve_latencies: list[float] = []
    generate_latencies: list[float] = []
    keyword_rates: list[float] = []
    citation_compliant = 0
    unanswerable_total = 0
    refusal_hits = 0

    cat_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "hit": 0})
    details: list[dict[str, Any]] = []

    for item in items:
        qid = item["id"]
        category = item["category"]
        question = item["question"]
        is_unanswerable = bool(item.get("unanswerable", False))
        expected_file = item.get("expected_file", "")
        expected_pages = set(item.get("expected_pages", []))
        expected_keywords = item.get("expected_keywords", [])

        t0 = time.perf_counter()
        if mode == "retrieve":
            if isinstance(engine, HybridRAGv2):
                hits = engine.retrieve(question, top_k=top_k, use_reranker=use_reranker)
            else:
                hits = engine.retrieve(question, top_k=top_k)
            ret_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            gen_ms = 0.0
            answer_text = ""
        else:
            if isinstance(engine, HybridRAGv2):
                ans = engine.query(
                    question,
                    top_k=top_k,
                    use_reranker=use_reranker,
                    provider=provider,
                    model=model,
                )
            else:
                ans = engine.query(question, top_k=top_k, provider=provider, model=model)
            hits = ans.citations
            ret_ms = ans.retrieve_ms
            gen_ms = ans.generate_ms
            answer_text = ans.answer
            generate_latencies.append(gen_ms)

        retrieve_latencies.append(ret_ms)
        hit_pairs = [(h.source_file, h.page, h.score) for h in hits]

        record: dict[str, Any] = {
            "id": qid,
            "category": category,
            "question": question,
            "unanswerable": is_unanswerable,
            "expected": {"file": expected_file, "pages": sorted(expected_pages)},
            "retrieved": [{"file": f, "page": p, "score": s} for f, p, s in hit_pairs],
            "retrieve_ms": ret_ms,
        }

        if not is_unanswerable:
            answerable_total += 1
            cat_stats[category]["total"] += 1

            doc_hit = any(f == expected_file for f, _, _ in hit_pairs)
            first_page_rank = next(
                (
                    rank
                    for rank, (f, p, _) in enumerate(hit_pairs, start=1)
                    if f == expected_file and p in expected_pages
                ),
                None,
            )
            page_hit = first_page_rank is not None
            rr = (1.0 / first_page_rank) if first_page_rank else 0.0

            if doc_hit:
                doc_hits += 1
            if page_hit:
                page_hits += 1
                cat_stats[category]["hit"] += 1
            reciprocal_ranks.append(rr)

            record["doc_hit"] = doc_hit
            record["page_hit"] = page_hit
            record["mrr"] = round(rr, 4)

            if mode == "full":
                ans_lower = answer_text.lower()
                kw_matched = sum(1 for kw in expected_keywords if kw.lower() in ans_lower)
                kw_rate = (kw_matched / len(expected_keywords)) if expected_keywords else 1.0
                has_citation = bool(CITATION_PATTERN.search(answer_text))
                keyword_rates.append(kw_rate)
                if has_citation:
                    citation_compliant += 1
                record["answer"] = answer_text
                record["keyword_hit_rate"] = round(kw_rate, 3)
                record["has_citation"] = has_citation
                record["generate_ms"] = gen_ms
        else:
            unanswerable_total += 1
            if mode == "full":
                ans_lower = answer_text.lower()
                refused = any(m.lower() in ans_lower for m in REFUSAL_MARKERS)
                if refused:
                    refusal_hits += 1
                record["answer"] = answer_text
                record["refused_correctly"] = refused
                record["generate_ms"] = gen_ms

        details.append(record)

    recall_at_k = round((page_hits / answerable_total) * 100.0, 2) if answerable_total else 0.0
    doc_hit_rate = round((doc_hits / answerable_total) * 100.0, 2) if answerable_total else 0.0
    mrr_avg = round(statistics.mean(reciprocal_ranks), 4) if reciprocal_ranks else 0.0

    summary: dict[str, Any] = {
        "version": label,
        "mode": mode,
        "top_k": top_k,
        "qdrant_mode": engine.qdrant_mode,
        "answerable_count": answerable_total,
        "unanswerable_count": unanswerable_total,
        "page_recall_at_k_pct": recall_at_k,
        "page_hits": page_hits,
        "doc_hit_rate_pct": doc_hit_rate,
        "mrr": mrr_avg,
        "retrieve_p95_ms": calc_percentile(retrieve_latencies, 95),
        "category_recall": {
            cat: {
                "hit": st["hit"],
                "total": st["total"],
                "recall_pct": round((st["hit"] / st["total"]) * 100.0, 1) if st["total"] else 0.0,
            }
            for cat, st in sorted(cat_stats.items())
        },
    }
    if mode == "full":
        summary["avg_keyword_hit_pct"] = (
            round(statistics.mean(keyword_rates) * 100.0, 2) if keyword_rates else 0.0
        )
        summary["citation_compliance_pct"] = (
            round((citation_compliant / answerable_total) * 100.0, 2) if answerable_total else 0.0
        )
        summary["unanswerable_refusal_pct"] = (
            round((refusal_hits / unanswerable_total) * 100.0, 2) if unanswerable_total else 0.0
        )
        summary["generate_p95_ms"] = calc_percentile(generate_latencies, 95)

    return {"summary": summary, "details": details}


def print_single_report(res: dict[str, Any]) -> None:
    s = res["summary"]
    details = res["details"]
    top_k = s["top_k"]
    print(f"\n================ {s['version']} 评测汇总 ================")
    print(
        f"Page Recall@{top_k} : {s['page_recall_at_k_pct']}% ({s['page_hits']}/{s['answerable_count']})"
    )
    print(f"Doc  Hit@{top_k}    : {s['doc_hit_rate_pct']}%")
    print(f"MRR              : {s['mrr']}")
    print(f"Retrieve P95     : {s['retrieve_p95_ms']} ms")
    print("分类召回拆解:")
    for cat, st in s["category_recall"].items():
        print(f"  - {cat:<16}: {st['recall_pct']}% ({st['hit']}/{st['total']})")
    if s["mode"] == "full":
        print(f"关键词命中率     : {s['avg_keyword_hit_pct']}%")
        print(f"页码引用规范率   : {s['citation_compliance_pct']}%")
        print(f"无答案正确拒答率 : {s['unanswerable_refusal_pct']}%")
        print(f"Generate P95     : {s['generate_p95_ms']} ms")

    missed = [d for d in details if not d["unanswerable"] and not d.get("page_hit")]
    if missed:
        print(f"未命中目标页 ({len(missed)} 条):")
        for m in missed:
            top3 = [(r["file"], r["page"]) for r in m["retrieved"][:3]]
            print(
                f"  - [{m['id']}][{m['category']}] 期望={m['expected']['file']} P.{m['expected']['pages']} "
                f"| 实际Top3={top3}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="BoardOps-Agent V1/V2 RAG 自动化评测与消融对比")
    parser.add_argument(
        "--version",
        choices=["v1", "v2_no_rerank", "v2", "compare"],
        default="v2",
        help="评测版本：v1=基线；v2_no_rerank=混合检索无重排；v2=完整混合+BGE精排；compare=三路消融对比",
    )
    parser.add_argument(
        "--eval-file",
        type=Path,
        default=Path("data/eval_sets/rag_qa_v1.jsonl"),
        help="评测集 JSONL 路径",
    )
    parser.add_argument("--top-k", type=int, default=5, help="检索返回 Top-K 数量")
    parser.add_argument("--ingest", action="store_true", help="评测前重建 V1 索引（兼容旧参数）")
    parser.add_argument("--ingest-v1", action="store_true", help="评测前重建 V1 索引")
    parser.add_argument("--ingest-v2", action="store_true", help="评测前重建 V2 结构化+BM25索引")
    parser.add_argument(
        "--mode",
        choices=["retrieve", "full"],
        default="retrieve",
        help="retrieve=仅评测检索召回；full=完整检索+LLM生成评测",
    )
    parser.add_argument("--provider", choices=["local", "gemini"], default=None)
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--output", type=Path, default=None, help="评测结果 JSON 输出路径")
    args = parser.parse_args()

    settings = get_settings()
    qdrant_client, qdrant_mode = create_qdrant_client(settings)
    items = load_eval_set(args.eval_file)

    try:
        rag_v1 = BaselineRAG(settings, qdrant_client=qdrant_client, qdrant_mode=qdrant_mode)
        rag_v2 = HybridRAGv2(settings, qdrant_client=qdrant_client, qdrant_mode=qdrant_mode)

        if args.ingest or args.ingest_v1:
            print(f"[Ingest V1] 正在入库 V1 Baseline（{qdrant_mode}）...")
            r1 = rag_v1.ingest_directory()
            print(
                f"            完成: {r1.total_pages}页 -> {r1.total_chunks}块 | 耗时={r1.elapsed_sec}s"
            )

        if args.ingest_v2:
            print(
                f"[Ingest V2] 正在执行 V2 结构化 Markdown 解析 + 父子分块 + BM25 + 向量入库（{qdrant_mode}）..."
            )
            r2 = rag_v2.ingest_directory()
            print(
                f"            完成: {r2.total_pages}页 -> {r2.total_chunks}块 | 维度={r2.vector_dim} | 耗时={r2.elapsed_sec}s"
            )

        if args.version == "compare":
            runs = [
                ("V1_Baseline_DenseOnly", rag_v1, False),
                ("V2a_Hybrid_BM25_RRF_NoRerank", rag_v2, False),
                ("V2b_Hybrid_BM25_RRF_BgeRerank", rag_v2, True),
            ]
            all_results: dict[str, Any] = {}
            for label, eng, use_rr in runs:
                print(f"\n>>> 正在评测 {label} ({len(items)} 题)...")
                res = evaluate_single_engine(
                    label,
                    eng,
                    items,
                    mode=args.mode,
                    top_k=args.top_k,
                    use_reranker=use_rr,
                    provider=args.provider,
                    model=args.model,
                )
                print_single_report(res)
                all_results[label] = res

            print("\n================ V1 vs V2a vs V2b 消融对比总表 ================")
            print(
                f"{'版本':<32} | {'Recall@5':>9} | {'exact_reg':>9} | {'MRR':>7} | {'P95(ms)':>8}"
            )
            print("-" * 78)
            for label, res in all_results.items():
                s = res["summary"]
                er = s["category_recall"].get("exact_register", {}).get("recall_pct", 0.0)
                print(
                    f"{label:<32} | {s['page_recall_at_k_pct']:>8.2f}% | "
                    f"{er:>8.1f}% | {s['mrr']:>7.4f} | {s['retrieve_p95_ms']:>8.2f}"
                )

            out_path = args.output or Path("eval/reports/rag_v1_vs_v2_report.json")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(all_results, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"\n消融对比完整明细已保存至: {out_path}")
        else:
            if args.version == "v1":
                label, eng, use_rr = "V1_Baseline_DenseOnly", rag_v1, False
                default_out = Path("eval/reports/rag_v1_report.json")
            elif args.version == "v2_no_rerank":
                label, eng, use_rr = "V2a_Hybrid_BM25_RRF_NoRerank", rag_v2, False
                default_out = Path("eval/reports/rag_v2a_report.json")
            else:
                label, eng, use_rr = "V2b_Hybrid_BM25_RRF_BgeRerank", rag_v2, True
                default_out = Path("eval/reports/rag_v2_report.json")

            res = evaluate_single_engine(
                label,
                eng,
                items,
                mode=args.mode,
                top_k=args.top_k,
                use_reranker=use_rr,
                provider=args.provider,
                model=args.model,
            )
            print_single_report(res)
            out_path = args.output or default_out
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n完整评测明细已保存至: {out_path}")
    finally:
        qdrant_client.close()


if __name__ == "__main__":
    main()
