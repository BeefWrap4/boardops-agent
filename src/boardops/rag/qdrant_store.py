"""Qdrant 检索后端适配器（实现 RetrievalStorePort）：支持 V3 原生 Dense+Sparse(IDF) 混合检索、Int8 标量量化与 12 万切片 Payload 索引。"""

from __future__ import annotations

import logging
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    IsEmptyCondition,
    MatchAny,
    MatchValue,
    Modifier,
    PayloadField,
    PayloadSchemaType,
    PointStruct,
    Prefetch,
    Range,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SparseVectorParams,
    VectorParams,
)

from boardops.ops.security import ACLContext, chunk_allowed_for_acl
from boardops.rag.parser import StructuredChunk
from boardops.rag.store_port import (
    RetrievedDocument,
    build_chunk_payload,
    compute_hardware_sparse_vector,
)

logger = logging.getLogger(__name__)

_PAYLOAD_INDEX_SCHEMA: tuple[tuple[str, PayloadSchemaType], ...] = (
    ("tenant_id", PayloadSchemaType.KEYWORD),
    ("allowed_depts", PayloadSchemaType.KEYWORD),
    ("security_level", PayloadSchemaType.INTEGER),
    ("doc_type", PayloadSchemaType.KEYWORD),
    ("subsystem", PayloadSchemaType.KEYWORD),
    ("chip_models", PayloadSchemaType.KEYWORD),
    ("source_file", PayloadSchemaType.KEYWORD),
    ("ingest_batch_id", PayloadSchemaType.KEYWORD),
)


class QdrantRetrievalStore:
    """封装 QdrantClient 实现统一 RetrievalStorePort 协议（兼容本地 :memory: / 文件模式与远程 Docker 集群）。"""

    backend_name: str = "qdrant"

    def __init__(
        self,
        client: QdrantClient,
        collection_name: str,
        *,
        use_native_hybrid: bool = True,
        enable_int8_quantization: bool = False,
        on_disk_vectors: bool = False,
        enable_payload_indexes: bool = True,
        owns_client: bool = False,
    ) -> None:
        self.client = client
        self.collection_name = collection_name
        self.supports_native_hybrid = bool(use_native_hybrid)
        self.enable_int8_quantization = bool(enable_int8_quantization)
        self.on_disk_vectors = bool(on_disk_vectors)
        self.enable_payload_indexes = bool(enable_payload_indexes)
        self._owns_client = owns_client
        self._payload_indexes_ready = False
        self._index_ready = False

    def index_exists(self) -> bool:
        exists = bool(self.client.collection_exists(self.collection_name))
        self._index_ready = exists
        return exists

    def ensure_payload_indexes(self) -> None:
        """为高选择率 ACL 与过滤字段建立 Payload Index（12 万切片过滤加速；本地 :memory: 模式静默跳过）。"""
        if not self.enable_payload_indexes or self._payload_indexes_ready:
            return
        if not self._index_ready and not self.index_exists():
            return
        # 本地 :memory: / QdrantLocal 客户端不支持非全文 Payload Index，静默跳过避免无意义 UserWarning
        if getattr(self.client, "_client", None).__class__.__name__ == "QdrantLocal":
            self._payload_indexes_ready = True
            return
        all_ok = True
        for field_name, schema_type in _PAYLOAD_INDEX_SCHEMA:
            try:
                self.client.create_payload_index(
                    collection_name=self.collection_name,
                    field_name=field_name,
                    field_schema=schema_type,
                )
            except Exception as exc:  # noqa: BLE001
                all_ok = False
                logger.warning("Qdrant payload index '%s' creation deferred: %s", field_name, exc)
        self._payload_indexes_ready = all_ok

    def ensure_index(self, vector_dim: int) -> None:
        if self._index_ready or self.index_exists():
            self.ensure_payload_indexes()
            return
        quant_cfg = (
            ScalarQuantization(
                scalar=ScalarQuantizationConfig(
                    type=ScalarType.INT8,
                    quantile=0.99,
                    always_ram=True,
                )
            )
            if self.enable_int8_quantization
            else None
        )
        vec_params = VectorParams(
            size=vector_dim,
            distance=Distance.COSINE,
            on_disk=True if self.on_disk_vectors else None,
        )
        kwargs: dict[str, Any] = {}
        if quant_cfg is not None:
            kwargs["quantization_config"] = quant_cfg

        if self.supports_native_hybrid:
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config={"dense": vec_params},
                sparse_vectors_config={"hw_sparse": SparseVectorParams(modifier=Modifier.IDF)},
                **kwargs,
            )
        else:
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=vec_params,
                **kwargs,
            )
        self._index_ready = True
        self._payload_indexes_ready = False
        self.ensure_payload_indexes()

    def delete_index(self) -> None:
        if self.index_exists():
            self.client.delete_collection(self.collection_name)
        self._index_ready = False
        self._payload_indexes_ready = False

    def build_point_struct(
        self,
        chunk: StructuredChunk,
        dense_vec: list[float] | None,
        *,
        allowed_depts: list[str] | None = None,
        security_level: int | None = None,
        tenant_id: str | None = None,
        ingest_batch_id: str | None = None,
    ) -> PointStruct:
        payload = build_chunk_payload(
            chunk,
            allowed_depts=allowed_depts,
            security_level=security_level,
            tenant_id=tenant_id,
            ingest_batch_id=ingest_batch_id,
        )
        if self.supports_native_hybrid:
            sparse_vec = compute_hardware_sparse_vector(chunk.child_text, is_query=False)
            vec_map: dict[str, Any] = {"hw_sparse": sparse_vec}
            if dense_vec is not None:
                vec_map["dense"] = dense_vec
            return PointStruct(id=chunk.chunk_id, vector=vec_map, payload=payload)
        if dense_vec is None:
            raise ValueError("Non-hybrid Qdrant collection requires a dense vector.")
        return PointStruct(id=chunk.chunk_id, vector=dense_vec, payload=payload)

    def upsert_chunks(
        self,
        chunks: list[StructuredChunk],
        dense_vectors: list[list[float] | None],
        *,
        allowed_depts: list[str] | None = None,
        security_level: int | None = None,
        tenant_id: str | None = None,
        ingest_batch_id: str | None = None,
        batch_size: int = 128,
    ) -> int:
        points = [
            self.build_point_struct(
                c,
                vec,
                allowed_depts=allowed_depts,
                security_level=security_level,
                tenant_id=tenant_id,
                ingest_batch_id=ingest_batch_id,
            )
            for c, vec in zip(chunks, dense_vectors, strict=True)
        ]
        step = max(1, int(batch_size))
        for i in range(0, len(points), step):
            self.client.upsert(collection_name=self.collection_name, points=points[i : i + step])
        return len(points)

    def delete_source(
        self,
        source_file: str,
        *,
        tenant_id: str | None = None,
        tenant_ids: set[str] | None = None,
        exclude_batch_id: str | None = None,
    ) -> None:
        if not self.index_exists():
            return
        conds: list[Any] = [FieldCondition(key="source_file", match=MatchValue(value=source_file))]
        if tenant_id is not None:
            conds.append(FieldCondition(key="tenant_id", match=MatchValue(value=tenant_id)))
        elif tenant_ids is not None:
            sorted_tids = sorted(tenant_ids)
            if "default" in tenant_ids:
                conds.append(
                    Filter(
                        should=[
                            FieldCondition(key="tenant_id", match=MatchAny(any=sorted_tids)),
                            IsEmptyCondition(is_empty=PayloadField(key="tenant_id")),
                        ]
                    )
                )
            else:
                conds.append(FieldCondition(key="tenant_id", match=MatchAny(any=sorted_tids)))
        must_not: list[Any] = []
        if exclude_batch_id:
            must_not.append(
                FieldCondition(key="ingest_batch_id", match=MatchValue(value=exclude_batch_id))
            )
        self.client.delete(
            collection_name=self.collection_name,
            points_selector=Filter(must=conds, must_not=must_not or None),
        )

    def _build_acl_filter(
        self,
        acl_context: ACLContext,
        *,
        doc_types: list[str] | None = None,
        subsystems: list[str] | None = None,
        chip_models: list[str] | None = None,
    ) -> Filter:
        must_conds: list[Any] = []
        if doc_types:
            must_conds.append(FieldCondition(key="doc_type", match=MatchAny(any=doc_types)))
        if subsystems:
            must_conds.append(FieldCondition(key="subsystem", match=MatchAny(any=subsystems)))
        if chip_models:
            norm_chips = [c.strip().upper() for c in chip_models if str(c).strip()]
            if norm_chips:
                must_conds.append(FieldCondition(key="chip_models", match=MatchAny(any=norm_chips)))

        must_conds.append(
            FieldCondition(
                key="security_level",
                range=Range(lte=acl_context.security_clearance),
            )
        )
        if acl_context.tenant_id == "default":
            must_conds.append(
                Filter(
                    should=[
                        FieldCondition(
                            key="tenant_id", match=MatchAny(any=["default", "__shared__"])
                        ),
                        IsEmptyCondition(is_empty=PayloadField(key="tenant_id")),
                    ]
                )
            )
        else:
            must_conds.append(
                FieldCondition(
                    key="tenant_id",
                    match=MatchAny(any=[acl_context.tenant_id, "__shared__"]),
                )
            )
        if acl_context.user_dept.lower() != "admin":
            must_conds.append(
                FieldCondition(
                    key="allowed_depts",
                    match=MatchAny(any=sorted({acl_context.user_dept.lower(), "public"})),
                )
            )
        return Filter(must=must_conds)

    def search(
        self,
        query_text: str,
        *,
        query_vector: list[float] | None,
        acl_context: ACLContext,
        top_k: int,
        recall_k: int = 25,
        doc_types: list[str] | None = None,
        subsystems: list[str] | None = None,
        chip_models: list[str] | None = None,
        has_exact_reg: bool = False,
    ) -> list[RetrievedDocument]:
        if not self._index_ready and not self.index_exists():
            raise RuntimeError(
                f"Qdrant 集合 '{self.collection_name}' 尚未初始化，请先执行入库同步。"
            )
        q_filter = self._build_acl_filter(
            acl_context,
            doc_types=doc_types,
            subsystems=subsystems,
            chip_models=chip_models,
        )
        fetch_limit = max(top_k, recall_k)

        if self.supports_native_hybrid:
            q_sparse = compute_hardware_sparse_vector(query_text, is_query=True)
            if query_vector is not None:
                prefetches = [
                    Prefetch(
                        query=query_vector,
                        using="dense",
                        filter=q_filter,
                        limit=recall_k,
                    ),
                    Prefetch(
                        query=q_sparse,
                        using="hw_sparse",
                        filter=q_filter,
                        limit=recall_k + (10 if has_exact_reg else 0),
                    ),
                ]
                resp = self.client.query_points(
                    collection_name=self.collection_name,
                    prefetch=prefetches,
                    query=FusionQuery(fusion=Fusion.RRF),
                    limit=fetch_limit,
                    with_payload=True,
                )
            else:
                resp = self.client.query_points(
                    collection_name=self.collection_name,
                    query=q_sparse,
                    using="hw_sparse",
                    query_filter=q_filter,
                    limit=fetch_limit,
                    with_payload=True,
                )
        else:
            if query_vector is None:
                return []
            resp = self.client.query_points(
                collection_name=self.collection_name,
                query=query_vector,
                query_filter=q_filter,
                limit=fetch_limit,
                with_payload=True,
            )

        out: list[RetrievedDocument] = []
        for hit in resp.points:
            doc = dict(hit.payload or {})
            if not chunk_allowed_for_acl(doc, acl_context):
                continue
            out.append(
                RetrievedDocument(
                    chunk_id=str(getattr(hit, "id", "") or doc.get("chunk_id") or ""),
                    score=float(hit.score),
                    payload=doc,
                    backend=self.backend_name,
                )
            )
        return out

    def count_documents(self) -> int:
        if not self.index_exists():
            return 0
        try:
            res = self.client.count(collection_name=self.collection_name, exact=True)
            return int(res.count)
        except Exception:  # noqa: BLE001
            return 0

    def close(self) -> None:
        if self._owns_client:
            self.client.close()
