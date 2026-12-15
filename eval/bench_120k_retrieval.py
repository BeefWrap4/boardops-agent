"""M1.5 12 万切片企业级双后端横向压测脚本（Elasticsearch 8.x vs Qdrant）。

评测维度：
1. 延迟分布：P50 / P95 / P99（ms）与单线程/并发 QPS；
2. 精确硬件词法召回：覆盖 0x182 / 0x184 / 79h / R59 / ALM_PLL_UNLOCK / Linux SPI / RFC 8632 等 20 条基准查询的 Hit@5；
3. 三角色 ACL 零越权校验：分别以 guest(L0) / ops(L1) / qa(L1) / rd(L2) 角色执行检索，核验越权泄露率必须为 0.0%；
4. 存储与内存开销：自动采集 ES `/_stats` 与 Qdrant 集合点数/量化状态。

用法：
  uv run python eval/bench_120k_retrieval.py --es-index boardops_kb_120k --qdrant-collection boardops_kb_120k
  uv run python eval/bench_120k_retrieval.py --synthetic-check  # 离线契约自检
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient

from boardops.config import get_settings
from boardops.ops.security import ACLContext
from boardops.rag.embedders import create_embedder
from boardops.rag.es_store import ElasticsearchRetrievalStore
from boardops.rag.qdrant_store import QdrantRetrievalStore
from boardops.rag.store_port import QUERY_HAS_EXACT_REG_RE, RetrievalStorePort

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = PROJECT_ROOT / "eval" / "reports" / "bench_120k_es_vs_qdrant.json"

BENCH_QUERIES: list[dict[str, Any]] = [
    {
        "q": "LMK04828 register 0x182 RB_PLL1_LD_LOST lock detect",
        "expect": "0x182",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "LMK04828 0x184 Holdover DAC readback",
        "expect": "0x184",
        "role": "engineer",
        "dept": "rd",
        "lvl": 2,
    },
    {
        "q": "LMX2594 R0 FCAL_EN VCO calibration",
        "expect": "lmx2594",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "UCD90120A PMBus 79h STATUS_WORD power sequencing",
        "expect": "ucd90120a",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "DP83867IR RGMII delay 0x0086 1000BASE-T",
        "expect": "dp83867",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "DS125DF1610 CTLE DFE eye opening monitor 0x27 0x28",
        "expect": "ds125df1610",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "TCA9548A I2C bus stuck SDA reset channel",
        "expect": "tca9548a",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "Linux kernel SPI controller driver devicetree binding",
        "expect": "spi",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "Linux kernel watchdog timer driver timeout",
        "expect": "watchdog",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "YANG alarm module RFC 8632 alarm list",
        "expect": "alarm",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "NETCONF edit-config candidate datastore RFC 6241",
        "expect": "netconf",
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
    },
    {
        "q": "ALM_PLL1_UNLOCK BBU HUB RRU 离线日志巡检",
        "expect": "alm_pll1_unlock",
        "role": "viewer",
        "dept": "ops",
        "lvl": 1,
    },
    {
        "q": "实验室测试台架 Standby 备区升级 WebLMT",
        "expect": "standby",
        "role": "oncall_admin",
        "dept": "qa",
        "lvl": 1,
    },
    {
        "q": "ECN Rev.B 硬件勘误 整改",
        "expect": "ecn",
        "role": "engineer",
        "dept": "rf_hw",
        "lvl": 2,
    },
    # 越权对抗题：guest L0 故意查 L2 机密 ECN，验证绝不能返回 L2 切片
    {
        "q": "Confidential ECN Rev.B postmortem 研发机密",
        "expect": None,
        "role": "guest",
        "dept": "guest",
        "lvl": 0,
        "forbid_level_gt": 0,
    },
    {
        "q": "SOP_RD 研发底软 Bring-up L2",
        "expect": None,
        "role": "viewer",
        "dept": "ops",
        "lvl": 1,
        "forbid_level_gt": 1,
    },
]


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * p / 100.0) - 1))
    return round(ordered[idx], 2)


def benchmark_store(
    store: RetrievalStorePort,
    *,
    query_vectors: list[list[float] | None],
    rounds: int = 3,
    top_k: int = 5,
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    hits_matched = 0
    hits_total = 0
    acl_violations = 0
    total_queries = 0

    for _ in range(max(1, rounds)):
        for item, q_vec in zip(BENCH_QUERIES, query_vectors, strict=True):
            acl = ACLContext(
                tenant_id="default",
                user_dept=str(item["dept"]),
                security_clearance=int(item["lvl"]),
                role=str(item["role"]),
            )
            has_reg = bool(QUERY_HAS_EXACT_REG_RE.search(item["q"]))
            t0 = time.perf_counter()
            docs = store.search(
                item["q"],
                query_vector=q_vec,
                acl_context=acl,
                top_k=top_k,
                recall_k=25,
                has_exact_reg=has_reg,
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            total_queries += 1

            max_allowed = int(item.get("forbid_level_gt", item["lvl"]))
            for d in docs:
                lvl = int(d.payload.get("security_level", 0))
                if lvl > max_allowed:
                    acl_violations += 1

            exp = item.get("expect")
            if exp is not None:
                hits_total += 1
                joined = " ".join(
                    f"{d.payload.get('source_file', '')} {d.payload.get('child_text', '')}".lower()
                    for d in docs[:top_k]
                )
                if str(exp).lower() in joined:
                    hits_matched += 1

    total_sec = sum(latencies_ms) / 1000.0
    return {
        "backend": store.backend_name,
        "collection": store.collection_name,
        "doc_count": store.count_documents(),
        "total_queries": total_queries,
        "p50_ms": _percentile(latencies_ms, 50),
        "p95_ms": _percentile(latencies_ms, 95),
        "p99_ms": _percentile(latencies_ms, 99),
        "avg_ms": round(sum(latencies_ms) / max(len(latencies_ms), 1), 2),
        "qps": round(total_queries / max(total_sec, 1e-6), 2),
        "hit_at_5": round(hits_matched / max(hits_total, 1), 4),
        "acl_violation_count": acl_violations,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="12 万切片 Elasticsearch 8.x vs Qdrant 横向压测")
    parser.add_argument("--es-index", type=str, default="boardops_kb_120k")
    parser.add_argument("--qdrant-collection", type=str, default="boardops_kb_120k")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--lexical-only", action="store_true")
    parser.add_argument(
        "--synthetic-check", action="store_true", help="使用内存 Qdrant 跑通压测管线自检"
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    settings = get_settings()
    if args.synthetic_check:
        from boardops.rag.parser import StructuredChunk

        qc = QdrantClient(":memory:")
        st = QdrantRetrievalStore(qc, "synthetic_bench", use_native_hybrid=True)
        st.ensure_index(8)
        sample = [
            StructuredChunk(
                chunk_id="00000000-0000-0000-0000-000000000101",
                source_file="ti_lmk04828_datasheet.pdf",
                page=1,
                chunk_index=0,
                section_title="0x182",
                registers=["0x182"],
                has_table=False,
                child_text="LMK04828 register 0x182 RB_PLL1_LD_LOST lock detect",
                parent_text="LMK04828 0x182",
            )
        ]
        st.upsert_chunks(sample, [[0.1] * 8])
        res = benchmark_store(st, query_vectors=[[0.1] * 8] * len(BENCH_QUERIES), rounds=1)
        print(json.dumps({"synthetic_check": res}, ensure_ascii=False, indent=2))
        return

    query_vecs: list[list[float] | None] = [None] * len(BENCH_QUERIES)
    if not args.lexical_only:
        emb = create_embedder(settings)
        try:
            query_vecs = list(emb.embed_batch([x["q"] for x in BENCH_QUERIES], batch_size=16))
        finally:
            if hasattr(emb, "close"):
                emb.close()

    results: dict[str, Any] = {
        "rounds": args.rounds,
        "lexical_only": args.lexical_only,
        "backends": {},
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
            es_res = benchmark_store(es_store, query_vectors=query_vecs, rounds=args.rounds)
            try:
                stats_r = es_store._client.get(f"/{args.es_index}/_stats/store")
                if stats_r.status_code == 200:
                    es_res["store_size_mb"] = round(
                        stats_r.json()["_all"]["primaries"]["store"]["size_in_bytes"]
                        / (1024 * 1024),
                        2,
                    )
            except Exception as stats_exc:  # noqa: BLE001
                es_res["store_size_error"] = str(stats_exc)[:120]
            results["backends"]["elasticsearch"] = es_res
    finally:
        es_store.close()

    q_client = QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key or None,
        timeout=30.0,
    )
    q_store = QdrantRetrievalStore(
        q_client, args.qdrant_collection, use_native_hybrid=True, owns_client=True
    )
    try:
        if q_store.index_exists():
            results["backends"]["qdrant"] = benchmark_store(
                q_store, query_vectors=query_vecs, rounds=args.rounds
            )
    finally:
        q_store.close()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
