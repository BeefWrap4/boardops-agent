"""V1 Baseline RAG 自动化评测脚本。

支持两种运行模式：
1. --mode retrieve（默认，几秒跑完）：只评估检索质量（Page Recall@K、Doc Hit@K、MRR、分类拆解、失败 Case 打印）。
2. --mode full（完整端到端）：检索 + 调用本地/云端 LLM 生成回答，统计关键词命中率、页码溯源规范率、无答案拒答率与 P95 耗时。

示例用法：
    # 首次运行：先入库 PDF，再跑纯检索基线评测
    uv run python eval/run_rag_eval.py --ingest --mode retrieve

    # 完整端到端评测（使用本地 Ollama 模型，保存报表到 eval/reports/）
    uv run python eval/run_rag_eval.py --mode full --provider local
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

from boardops.llm.client import ProviderName
from boardops.rag.baseline import BaselineRAG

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


def main() -> None:
    parser = argparse.ArgumentParser(description="BoardOps-Agent V1 Baseline RAG 自动化评测")
    parser.add_argument(
        "--eval-file",
        type=Path,
        default=Path("data/eval_sets/rag_qa_v1.jsonl"),
        help="评测集 JSONL 路径",
    )
    parser.add_argument("--top-k", type=int, default=5, help="检索返回 Top-K 数量")
    parser.add_argument("--ingest", action="store_true", help="评测前重新扫描 PDF 并入库 Qdrant")
    parser.add_argument(
        "--mode",
        choices=["retrieve", "full"],
        default="retrieve",
        help="retrieve=仅评测检索召回；full=完整检索+LLM生成评测",
    )
    parser.add_argument(
        "--provider",
        choices=["local", "gemini"],
        default=None,
        help="full 模式下指定大模型后端（默认读取 .env）",
    )
    parser.add_argument("--model", type=str, default=None, help="可选：覆盖模型名称")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("eval/reports/rag_v1_report.json"),
        help="评测明细 JSON 输出路径",
    )
    args = parser.parse_args()

    rag = BaselineRAG()
    try:
        if args.ingest:
            print(f"[1/2] 正在入库 PDF 手册（Qdrant 模式: {rag.qdrant_mode}）...")
            report = rag.ingest_directory()
            print(
                f"      入库完成: 文件={report.files_processed} | 总页数={report.total_pages} | "
                f"总分块={report.total_chunks} | 维度={report.vector_dim} | 耗时={report.elapsed_sec}s"
            )

        items = load_eval_set(args.eval_file)
        print(f"[2/2] 开始评测 {len(items)} 题 | mode={args.mode} | top_k={args.top_k} | {rag.qdrant_mode}")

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
            if args.mode == "retrieve":
                hits = rag.retrieve(question, top_k=args.top_k)
                ret_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                gen_ms = 0.0
                answer_text = ""
            else:
                provider: ProviderName | None = args.provider
                ans = rag.query(question, top_k=args.top_k, provider=provider, model=args.model)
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
                "retrieved": [
                    {"file": f, "page": p, "score": s} for f, p, s in hit_pairs
                ],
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

                if args.mode == "full":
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
                if args.mode == "full":
                    ans_lower = answer_text.lower()
                    refused = any(m.lower() in ans_lower for m in REFUSAL_MARKERS)
                    if refused:
                        refusal_hits += 1
                    record["answer"] = answer_text
                    record["refused_correctly"] = refused
                    record["generate_ms"] = gen_ms

            details.append(record)

        # 汇总核心指标
        recall_at_k = round((page_hits / answerable_total) * 100.0, 2) if answerable_total else 0.0
        doc_hit_rate = round((doc_hits / answerable_total) * 100.0, 2) if answerable_total else 0.0
        mrr_avg = round(statistics.mean(reciprocal_ranks), 4) if reciprocal_ranks else 0.0

        summary: dict[str, Any] = {
            "version": "V1_Baseline_FixedChunk_DenseOnly",
            "mode": args.mode,
            "top_k": args.top_k,
            "qdrant_mode": rag.qdrant_mode,
            "answerable_count": answerable_total,
            "unanswerable_count": unanswerable_total,
            "page_recall_at_k_pct": recall_at_k,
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
        if args.mode == "full":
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

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps({"summary": summary, "details": details}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 控制台打印清晰报表
        print("\n================ V1 Baseline 评测汇总 ================")
        print(f"Page Recall@{args.top_k} : {recall_at_k}% ({page_hits}/{answerable_total})")
        print(f"Doc  Hit@{args.top_k}    : {doc_hit_rate}% ({doc_hits}/{answerable_total})")
        print(f"MRR              : {mrr_avg}")
        print(f"Retrieve P95     : {summary['retrieve_p95_ms']} ms")
        print("分类召回拆解:")
        for cat, st in summary["category_recall"].items():
            print(f"  - {cat:<16}: {st['recall_pct']}% ({st['hit']}/{st['total']})")
        if args.mode == "full":
            print(f"关键词命中率     : {summary['avg_keyword_hit_pct']}%")
            print(f"页码引用规范率   : {summary['citation_compliance_pct']}%")
            print(f"无答案正确拒答率 : {summary['unanswerable_refusal_pct']}% ({refusal_hits}/{unanswerable_total})")
            print(f"Generate P95     : {summary['generate_p95_ms']} ms")

        missed = [d for d in details if not d["unanswerable"] and not d.get("page_hit")]
        if missed:
            print(f"\n未命中目标页的 Case ({len(missed)} 条，第 2 周重点优化靶子):")
            for m in missed:
                top3 = [(r["file"], r["page"]) for r in m["retrieved"][:3]]
                print(
                    f"  - [{m['id']}][{m['category']}] 期望={m['expected']['file']} P.{m['expected']['pages']} "
                    f"| 实际Top3={top3}"
                )
        print(f"\n完整评测明细已保存至: {args.output}")
    finally:
        rag.close()


if __name__ == "__main__":
    main()
