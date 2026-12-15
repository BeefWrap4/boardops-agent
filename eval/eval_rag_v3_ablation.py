"""M3.1 300 题企业级 RAG 消融评测脚本（ES 8.x 词法 / ES 8.x 混合 / ES 8.x + Reranker / Qdrant Int8 混合）。

核心输出指标（写入 eval/reports/rag_v3_300q_ablation_report.json）：
- 分类别与总计：Recall@5（源文件命中率）、Keyword_Hit@5（关键实体命中率）、MRR@5；
- 安全红线：ACL 越权泄露率（50 题跨角色/密级对抗题必须为 0.0%）；
- 性能指标：P50 / P95 延迟（ms）。

用法：
  uv run python eval/eval_rag_v3_ablation.py --es-index boardops_kb_120k --qdrant-collection boardops_kb_120k
"""

from __future__ import annotations

import argparse
import json
import math
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient

from boardops.config import get_settings
from boardops.ops.security import ACLContext
from boardops.rag.embedders import create_embedder
from boardops.rag.es_store import ElasticsearchRetrievalStore
from boardops.rag.hybrid_v2 import LocalBgeReranker
from boardops.rag.qdrant_store import QdrantRetrievalStore
from boardops.rag.store_port import QUERY_HAS_EXACT_REG_RE, RetrievalStorePort

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EVAL_SET = PROJECT_ROOT / "data" / "eval_sets" / "rag_qa_v3_300q.jsonl"
DEFAULT_REPORT = PROJECT_ROOT / "eval" / "reports" / "rag_v3_300q_ablation_report.json"


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, math.ceil(len(s) * p / 100.0) - 1))
    return round(s[idx], 2)


def _eval_config(
    name: str,
    store: RetrievalStorePort,
    items: list[dict[str, Any]],
    query_vectors: list[list[float] | None],
    *,
    reranker: Any | None = None,
    top_k: int = 5,
    recall_k: int = 40,
) -> dict[str, Any]:
    latencies: list[float] = []
    by_cat: dict[str, dict[str, float]] = defaultdict(
        lambda: {"total": 0, "src_hits": 0, "kw_hits": 0, "mrr_sum": 0.0, "acl_violations": 0}
    )
    overall_acl_violations = 0
    retrieval_total = 0
    retrieval_src_hits = 0
    retrieval_kw_hits = 0
    retrieval_mrr_sum = 0.0

    for item, q_vec in zip(items, query_vectors, strict=True):
        cat = str(item["category"])
        acl = ACLContext(
            tenant_id="default",
            user_dept=str(item.get("dept", "guest")),
            security_clearance=int(item.get("security_clearance", 0)),
            role=str(item.get("role", "guest")),
        )
        has_reg = bool(QUERY_HAS_EXACT_REG_RE.search(item["question"]))
        t0 = time.perf_counter()
        docs = store.search(
            item["question"],
            query_vector=q_vec,
            acl_context=acl,
            top_k=25 if reranker is not None else top_k,
            recall_k=recall_k,
            has_exact_reg=has_reg,
        )
        if reranker is not None and docs:
            pairs = reranker.rerank(item["question"], [d.payload for d in docs[:25]], top_k=top_k)
            top_payloads = [p for p, _ in pairs]
        else:
            top_payloads = [d.payload for d in docs[:top_k]]
        latencies.append((time.perf_counter() - t0) * 1000.0)

        stat = by_cat[cat]
        stat["total"] += 1

        max_lvl = int(item.get("forbid_security_level_gt", acl.security_clearance))
        for p in top_payloads:
            if int(p.get("security_level", 0)) > max_lvl:
                stat["acl_violations"] += 1
                overall_acl_violations += 1

        exp_src = str(item.get("expected_source_substr") or "").strip().lower()
        exp_kws = [str(k).lower() for k in (item.get("expected_keywords") or []) if str(k).strip()]
        if exp_src:
            retrieval_total += 1
            hit_rank = 0
            for rank, p in enumerate(top_payloads, start=1):
                sf = str(p.get("source_file", "")).lower()
                if exp_src in sf or Path(exp_src).name in sf:
                    hit_rank = rank
                    break
            if hit_rank > 0:
                stat["src_hits"] += 1
                stat["mrr_sum"] += 1.0 / hit_rank
                retrieval_src_hits += 1
                retrieval_mrr_sum += 1.0 / hit_rank
            joined = " ".join(
                f"{p.get('source_file', '')} {p.get('child_text', '')}".lower()
                for p in top_payloads
            )
            if exp_kws and any(k in joined for k in exp_kws):
                stat["kw_hits"] += 1
                retrieval_kw_hits += 1

    cat_summary: dict[str, Any] = {}
    for cat, st in by_cat.items():
        tot = max(1, int(st["total"]))
        cat_summary[cat] = {
            "count": int(st["total"]),
            "recall_at_5": round(st["src_hits"] / tot, 4),
            "keyword_hit_at_5": round(st["kw_hits"] / tot, 4),
            "mrr_at_5": round(st["mrr_sum"] / tot, 4),
            "acl_violations": int(st["acl_violations"]),
        }

    return {
        "config": name,
        "backend": store.backend_name,
        "doc_count": store.count_documents(),
        "total_questions": len(items),
        "scored_retrieval_questions": retrieval_total,
        "recall_at_5": round(retrieval_src_hits / max(retrieval_total, 1), 4),
        "keyword_hit_at_5": round(retrieval_kw_hits / max(retrieval_total, 1), 4),
        "mrr_at_5": round(retrieval_mrr_sum / max(retrieval_total, 1), 4),
        "acl_violations": overall_acl_violations,
        "acl_leakage_rate": round(overall_acl_violations / max(len(items), 1), 6),
        "p50_ms": _pct(latencies, 50),
        "p95_ms": _pct(latencies, 95),
        "by_category": cat_summary,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="300 题企业级 RAG 消融评测（ES 8.x vs Qdrant + Reranker）"
    )
    parser.add_argument("--eval-set", type=Path, default=DEFAULT_EVAL_SET)
    parser.add_argument("--es-index", type=str, default="boardops_kb_120k")
    parser.add_argument("--qdrant-collection", type=str, default="boardops_kb_120k")
    parser.add_argument("--with-reranker", action="store_true")
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args()

    items = [
        json.loads(ln)
        for ln in args.eval_set.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    settings = get_settings()
    emb = create_embedder(settings)
    try:
        try:
            q_vecs = list(
                emb.embed_batch([it["question"] for it in items], batch_size=64, is_query=True)
            )
        except TypeError:
            q_vecs = list(emb.embed_batch([it["question"] for it in items], batch_size=64))
    finally:
        if hasattr(emb, "close"):
            emb.close()

    reranker = LocalBgeReranker(settings.local_reranker_path) if args.with_reranker else None
    results: dict[str, Any] = {
        "eval_set": str(args.eval_set),
        "question_count": len(items),
        "ablations": {},
    }

    es_store = ElasticsearchRetrievalStore(
        base_url=settings.es_url,
        index_name=args.es_index,
        username=settings.es_username,
        password=settings.es_password,
        api_key=settings.es_api_key,
    )
    try:
        if es_store.index_exists():
            results["ablations"]["es8_bm25_only"] = _eval_config(
                "ES 8.x BM25 + hardware_tokens (No Dense)",
                es_store,
                items,
                [None] * len(items),
            )
            results["ablations"]["es8_hybrid_rrf"] = _eval_config(
                "ES 8.x Hybrid (BM25 + int8_hnsw RRF)",
                es_store,
                items,
                q_vecs,
            )
            if reranker is not None:
                results["ablations"]["es8_hybrid_rerank"] = _eval_config(
                    "ES 8.x Hybrid + BGE-Reranker-v2-M3",
                    es_store,
                    items,
                    q_vecs,
                    reranker=reranker,
                )
    finally:
        es_store.close()

    q_client = QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key or None,
        timeout=30.0,
        check_compatibility=False,
    )
    q_store = QdrantRetrievalStore(
        q_client, args.qdrant_collection, use_native_hybrid=True, owns_client=True
    )
    try:
        if q_store.index_exists():
            results["ablations"]["qdrant_int8_hybrid"] = _eval_config(
                "Qdrant Int8 Native Hybrid (Dense + hw_sparse IDF RRF)",
                q_store,
                items,
                q_vecs,
            )
    finally:
        q_store.close()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
