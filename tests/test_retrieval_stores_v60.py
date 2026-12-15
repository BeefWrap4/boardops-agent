"""M1.1 单元测试：RetrievalStorePort 协议、Elasticsearch 8.x 主库、Qdrant Int8/Payload 索引与 ACL 零越权校验。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from qdrant_client import QdrantClient

from boardops.config import Settings
from boardops.ops.security import ACLContext
from boardops.rag.es_store import ElasticsearchRetrievalStore
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.rag.parser import StructuredChunk
from boardops.rag.qdrant_store import QdrantRetrievalStore
from boardops.rag.store_port import RetrievalStorePort


class _StubEmbedder:
    def __init__(self, dim: int = 8, fail: bool = False) -> None:
        self.dim = dim
        self.fail = fail

    def embed_batch(self, texts: list[str], *, batch_size: int = 16) -> list[list[float]]:
        _ = batch_size
        if self.fail:
            raise RuntimeError("embedder offline")
        out: list[list[float]] = []
        for t in texts:
            seed = float((sum(ord(c) for c in t) % 97) + 1)
            vec = [seed / (i + 10.0) for i in range(self.dim)]
            norm = sum(x * x for x in vec) ** 0.5
            out.append([x / norm for x in vec])
        return out


class _StubReranker:
    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[tuple[dict[str, Any], float]]:
        _ = query
        return [(c, 0.95 - idx * 0.01) for idx, c in enumerate(candidates[:top_k])]


class _FakeESServer:
    """内存级 ES 8.x REST 模拟器，验证建表、_bulk、_delete_by_query 与 _msearch ACL 前置过滤。"""

    def __init__(self, *, has_ik: bool = False) -> None:
        self.has_ik = has_ik
        self.indices: dict[str, dict[str, Any]] = {}
        self.docs: dict[str, dict[str, dict[str, Any]]] = {}
        self.last_msearch_bodies: list[dict[str, Any]] = []
        self.last_delete_query: dict[str, Any] | None = None

    def _matches_filter(self, doc: dict[str, Any], filt: dict[str, Any]) -> bool:
        if "term" in filt:
            k, v = next(iter(filt["term"].items()))
            val = doc.get(k)
            return v in val if isinstance(val, list) else val == v
        if "terms" in filt:
            k, vals = next(iter(filt["terms"].items()))
            val = doc.get(k)
            if isinstance(val, list):
                return any(x in vals for x in val)
            return val in vals
        if "range" in filt:
            k, cond = next(iter(filt["range"].items()))
            val = doc.get(k)
            if val is None:
                return False
            return not ("lte" in cond and val > cond["lte"])
        if "exists" in filt:
            return filt["exists"]["field"] in doc and doc[filt["exists"]["field"]] is not None
        if "bool" in filt:
            b = filt["bool"]
            for f in b.get("filter", []):
                if not self._matches_filter(doc, f):
                    return False
            for f in b.get("must_not", []):
                if self._matches_filter(doc, f):
                    return False
            should = b.get("should", [])
            if should:
                min_m = int(b.get("minimum_should_match", 1))
                matched = sum(1 for s in should if self._matches_filter(doc, s))
                if matched < min_m:
                    return False
            return True
        return True

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method.upper()

        if path == "/_cat/plugins":
            plugins = [{"component": "analysis-ik"}] if self.has_ik else []
            return httpx.Response(200, json=plugins)

        if path == "/_bulk" and method == "POST":
            lines = [ln for ln in request.content.decode("utf-8").splitlines() if ln.strip()]
            items = []
            for i in range(0, len(lines), 2):
                meta = json.loads(lines[i])["index"]
                doc = json.loads(lines[i + 1])
                idx = meta["_index"]
                did = meta["_id"]
                self.docs.setdefault(idx, {})[did] = doc
                items.append({"index": {"_id": did, "status": 201}})
            return httpx.Response(200, json={"errors": False, "items": items})

        if path == "/_msearch" and method == "POST":
            lines = [ln for ln in request.content.decode("utf-8").splitlines() if ln.strip()]
            responses = []
            self.last_msearch_bodies = []
            for i in range(0, len(lines), 2):
                meta = json.loads(lines[i])
                body = json.loads(lines[i + 1])
                self.last_msearch_bodies.append(body)
                idx = meta["index"]
                all_docs = self.docs.get(idx, {})
                if "knn" in body:
                    filt = body["knn"].get("filter", {})
                    q_vec = body["knn"]["query_vector"]
                    scored = []
                    for did, doc in all_docs.items():
                        if not self._matches_filter(doc, filt):
                            continue
                        dvec = doc.get("dense_vector")
                        if not dvec:
                            continue
                        score = sum(a * b for a, b in zip(q_vec, dvec, strict=False))
                        scored.append((did, score, doc))
                    scored.sort(key=lambda x: x[1], reverse=True)
                    hits = [
                        {
                            "_id": did,
                            "_score": float(sc),
                            "_source": {
                                k: v
                                for k, v in d.items()
                                if k not in ("dense_vector", "hardware_tokens")
                            },
                        }
                        for did, sc, d in scored[: body.get("size", 10)]
                    ]
                    responses.append({"hits": {"hits": hits}})
                else:
                    q_bool = body["query"]["bool"]
                    filt = {"bool": {"filter": q_bool.get("filter", [])}}
                    q_terms = set()
                    for s in q_bool.get("should", []):
                        if "multi_match" in s:
                            q_terms.update(s["multi_match"]["query"].lower().split())
                        if "match" in s and "hardware_tokens" in s["match"]:
                            q_terms.update(s["match"]["hardware_tokens"]["query"].lower().split())
                    scored = []
                    for did, doc in all_docs.items():
                        if not self._matches_filter(doc, filt):
                            continue
                        hay = (
                            f"{doc.get('child_text', '')} {doc.get('hardware_tokens', '')}".lower()
                        )
                        overlap = sum(1 for t in q_terms if t and t in hay)
                        if overlap > 0:
                            scored.append((did, float(overlap), doc))
                    scored.sort(key=lambda x: x[1], reverse=True)
                    hits = [
                        {
                            "_id": did,
                            "_score": float(sc),
                            "_source": {
                                k: v
                                for k, v in d.items()
                                if k not in ("dense_vector", "hardware_tokens")
                            },
                        }
                        for did, sc, d in scored[: body.get("size", 10)]
                    ]
                    responses.append({"hits": {"hits": hits}})
            return httpx.Response(200, json={"responses": responses})

        parts = [p for p in path.split("/") if p]
        if len(parts) == 1:
            idx = parts[0]
            if method == "HEAD":
                return httpx.Response(200 if idx in self.indices else 404)
            if method == "PUT":
                self.indices[idx] = json.loads(request.content.decode("utf-8"))
                self.docs.setdefault(idx, {})
                return httpx.Response(200, json={"acknowledged": True})
            if method == "DELETE":
                existed = idx in self.indices
                self.indices.pop(idx, None)
                self.docs.pop(idx, None)
                return httpx.Response(200 if existed else 404, json={"acknowledged": True})
        if len(parts) == 2 and parts[1] == "_count":
            idx = parts[0]
            return httpx.Response(200, json={"count": len(self.docs.get(idx, {}))})
        if len(parts) == 2 and parts[1] == "_delete_by_query" and method == "POST":
            idx = parts[0]
            body = json.loads(request.content.decode("utf-8"))
            self.last_delete_query = body
            q = body["query"]
            to_del = [
                did for did, doc in self.docs.get(idx, {}).items() if self._matches_filter(doc, q)
            ]
            for did in to_del:
                self.docs[idx].pop(did, None)
            return httpx.Response(200, json={"deleted": len(to_del)})
        return httpx.Response(404, json={"error": f"unhandled {method} {path}"})


def _make_sample_chunks() -> list[StructuredChunk]:
    return [
        StructuredChunk(
            chunk_id="00000000-0000-0000-0000-000000000001",
            source_file="ti_lmk04828_datasheet.pdf",
            page=42,
            chunk_index=0,
            section_title="PLL1 Lock Detect",
            registers=["0x182", "RB_PLL1_LD_LOST"],
            has_table=True,
            child_text="LMK04828 register 0x182 RB_PLL1_LD_LOST bitfield definition.",
            parent_text="Full page for LMK04828 0x182.",
            doc_type="datasheet_pdf",
            subsystem="clock",
            chip_models=["LMK04828"],
            source_locator="P.42",
        ),
        StructuredChunk(
            chunk_id="00000000-0000-0000-0000-000000000002",
            source_file="ECN_2026_Hardware_Errata.docx",
            page=1,
            chunk_index=0,
            section_title="Confidential Clock Errata",
            registers=["0x184"],
            has_table=False,
            child_text="Confidential ECN: LMK04828 register 0x184 rework in Rev.B board.",
            parent_text="Full confidential ECN text for 0x184.",
            doc_type="docx",
            subsystem="clock",
            chip_models=["LMK04828"],
            source_locator="Sec.1",
        ),
    ]


def test_qdrant_retrieval_store_protocol_acl_and_cow() -> None:
    """验证 QdrantRetrievalStore 满足 RetrievalStorePort、支持 ACL 前置隔离与 Copy-on-Write 清理。"""
    client = QdrantClient(":memory:")
    store = QdrantRetrievalStore(
        client,
        "test_qdrant_v60",
        use_native_hybrid=True,
        enable_int8_quantization=False,
        enable_payload_indexes=True,
    )
    assert isinstance(store, RetrievalStorePort)

    chunks = _make_sample_chunks()
    embedder = _StubEmbedder(dim=8)
    vecs = embedder.embed_batch([c.child_text for c in chunks])
    store.ensure_index(8)
    assert store.upsert_chunks(chunks, vecs, ingest_batch_id="batch_a") == 2
    assert store.count_documents() == 2

    # 访客 (L0) 仅可见公开 datasheet，绝不可见 L2 机密 ECN
    guest_acl = ACLContext(
        tenant_id="default", user_dept="guest", security_clearance=0, role="guest"
    )
    hits_guest = store.search(
        "LMK04828 0x184 0x182",
        query_vector=vecs[1],
        acl_context=guest_acl,
        top_k=5,
        has_exact_reg=True,
    )
    assert len(hits_guest) == 1
    assert hits_guest[0].payload["source_file"] == "ti_lmk04828_datasheet.pdf"

    # rf_hw 研发 (L2) 可同时看到公开与机密文档
    rd_acl = ACLContext(
        tenant_id="default", user_dept="rf_hw", security_clearance=2, role="engineer"
    )
    hits_rd = store.search(
        "LMK04828 0x184",
        query_vector=vecs[1],
        acl_context=rd_acl,
        top_k=5,
        has_exact_reg=True,
    )
    assert {h.payload["source_file"] for h in hits_rd} == {
        "ti_lmk04828_datasheet.pdf",
        "ECN_2026_Hardware_Errata.docx",
    }

    # Copy-on-Write: 删除旧批次但保留 batch_a 不应误删
    store.delete_source("ti_lmk04828_datasheet.pdf", exclude_batch_id="batch_a")
    assert store.count_documents() == 2
    store.delete_source("ti_lmk04828_datasheet.pdf", exclude_batch_id="batch_b")
    assert store.count_documents() == 1


def test_elasticsearch_retrieval_store_mapping_acl_rrf_and_degradation() -> None:
    """验证 ElasticsearchRetrievalStore 的 int8_hnsw 建表、IK 自动探测、前置 ACL、RRF 与 BM25 降级。"""
    fake_es = _FakeESServer(has_ik=True)
    http_client = httpx.Client(
        transport=httpx.MockTransport(fake_es.handler), base_url="http://es.local:9200"
    )
    es_store = ElasticsearchRetrievalStore(
        base_url="http://es.local:9200",
        index_name="boardops_kb_test",
        use_ik_analyzer=True,
        http_client=http_client,
    )
    assert isinstance(es_store, RetrievalStorePort)

    es_store.ensure_index(8)
    assert es_store.index_exists()
    mapping = fake_es.indices["boardops_kb_test"]["mappings"]["properties"]
    assert mapping["dense_vector"]["dims"] == 8
    assert mapping["dense_vector"]["index_options"]["type"] == "int8_hnsw"
    assert mapping["child_text"]["analyzer"] == "ik_max_word"
    assert mapping["hardware_tokens"]["analyzer"] == "hardware_whitespace"

    chunks = _make_sample_chunks()
    embedder = _StubEmbedder(dim=8)
    vecs = embedder.embed_batch([c.child_text for c in chunks])
    assert es_store.upsert_chunks(chunks, vecs, ingest_batch_id="b1") == 2
    assert es_store.count_documents() == 2

    # 1. Guest (L0) 前置 ACL 拦截 L2 机密 ECN，且 _msearch 同时下发 BM25 与 kNN 两路
    guest_acl = ACLContext(
        tenant_id="default", user_dept="guest", security_clearance=0, role="guest"
    )
    hits_guest = es_store.search(
        "LMK04828 0x182 0x184",
        query_vector=vecs[0],
        acl_context=guest_acl,
        top_k=5,
        has_exact_reg=True,
    )
    assert len(fake_es.last_msearch_bodies) == 2
    assert [h.payload["source_file"] for h in hits_guest] == ["ti_lmk04828_datasheet.pdf"]

    # 2. 跨租户隔离：tenant_b 无法看到 tenant_a 私有切片，仅可见 __shared__ 公开文档
    tenant_b_acl = ACLContext(
        tenant_id="tenant_b", user_dept="rf_hw", security_clearance=2, role="engineer"
    )
    hits_tb = es_store.search(
        "LMK04828 0x182 0x184",
        query_vector=vecs[1],
        acl_context=tenant_b_acl,
        top_k=5,
    )
    assert [h.payload["source_file"] for h in hits_tb] == ["ti_lmk04828_datasheet.pdf"]

    # 3. 稠密向量不可用时优雅降级纯 BM25（仅发 1 条查询）
    rd_acl = ACLContext(
        tenant_id="default", user_dept="rf_hw", security_clearance=2, role="engineer"
    )
    hits_bm25 = es_store.search(
        "0x184 Rev.B",
        query_vector=None,
        acl_context=rd_acl,
        top_k=5,
        has_exact_reg=True,
    )
    assert len(fake_es.last_msearch_bodies) == 1
    assert hits_bm25 and hits_bm25[0].payload["source_file"] == "ECN_2026_Hardware_Errata.docx"

    # 4. Copy-on-Write 删除旧批次
    es_store.delete_source(
        "ECN_2026_Hardware_Errata.docx", tenant_id="default", exclude_batch_id="b1"
    )
    assert es_store.count_documents() == 2
    es_store.delete_source(
        "ECN_2026_Hardware_Errata.docx", tenant_id="default", exclude_batch_id="b2"
    )
    assert es_store.count_documents() == 1
    es_store.close()


def test_hybrid_rag_v2_end_to_end_with_elasticsearch_store(tmp_path: Path) -> None:
    """验证 HybridRAGv2 注入 ElasticsearchRetrievalStore 后端到端入库与检索闭环（含嵌入降级）。"""
    fake_es = _FakeESServer(has_ik=False)
    http_client = httpx.Client(
        transport=httpx.MockTransport(fake_es.handler), base_url="http://es.local:9200"
    )
    es_store = ElasticsearchRetrievalStore(
        base_url="http://es.local:9200",
        index_name="boardops_e2e_test",
        use_ik_analyzer=True,  # 集群未装 IK 时自动降级 standard
        http_client=http_client,
    )

    doc_path = tmp_path / "Site_OAM_and_Log_Inspection_SOP.md"
    doc_path.write_text(
        "# LMK04828 巡检 SOP\n当寄存器 0x182 读出 0x05 且出现 ALM_PLL_UNLOCK 时，优先核查上联 HUB 时钟源。\n",
        encoding="utf-8",
    )

    cfg = Settings(
        allow_dev_defaults=True,
        rag_backend="elasticsearch",
        es_index_name="boardops_e2e_test",
        bm25_index_path=tmp_path / "bm25.json",
        index_manifest_path=tmp_path / "manifest.json",
    )
    rag = HybridRAGv2(
        settings=cfg,
        qdrant_client=QdrantClient(":memory:"),
        retrieval_store=es_store,
        embedder=_StubEmbedder(dim=8),  # type: ignore[arg-type]
        reranker=_StubReranker(),
    )

    res = rag.ingest_single_file_v3(
        doc_path,
        allowed_depts=["oncall", "ops", "admin"],
        security_level=1,
        tenant_id="tenant_a",
    )
    assert res["chunk_count"] >= 1
    assert res["collection"] == "boardops_e2e_test"
    assert (
        fake_es.indices["boardops_e2e_test"]["mappings"]["properties"]["child_text"]["analyzer"]
        == "standard"
    )

    ops_acl = ACLContext(tenant_id="tenant_a", user_dept="ops", security_clearance=1, role="viewer")
    hits = rag.retrieve("0x182 ALM_PLL_UNLOCK 上联 HUB", acl_context=ops_acl, top_k=3)
    assert len(hits) >= 1
    assert hits[0].source_file == "Site_OAM_and_Log_Inspection_SOP.md"

    # Fail-Closed: 未传 acl_context 直接返回空集
    assert rag.retrieve("0x182", acl_context=None, top_k=3) == []
    rag.close()
