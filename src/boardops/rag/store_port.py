"""统一检索存储抽象端口（RetrievalStorePort）及跨引擎共享硬件分词、RRF 与 ACL Payload 构造器。

架构目标（ADR-10）：
- 将 HybridRAGv2 编排层与具体检索引擎（Elasticsearch 8.x / Qdrant）解耦，满足 Hexagonal Port/Adapter 边界；
- 保证 ES 8.x 主库与 Qdrant 对比库写入完全一致的元数据、ACL（tenant_id / allowed_depts / security_level）及多模态溯源字段；
- 在十万～百万级切片区间支持双后端同语料横向压测，并保留未来千万级平滑扩展其他引擎的插槽。
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field
from qdrant_client.models import SparseVector

from boardops.ops.security import ACLContext, infer_document_acl
from boardops.rag.parser import StructuredChunk

HEX_RE = re.compile(r"0x[0-9a-f]+")
HEX_SUFFIX_TOKEN_RE = re.compile(r"\b(?=[0-9a-f]*\d)([0-9a-f]{2,4})h\b")
REG_RE = re.compile(r"\br\d{1,3}(?:\[\d+(?::\d+)?\])?\b")
ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]+")
QUERY_HAS_EXACT_REG_RE = re.compile(
    r"(?:0x[0-9A-Fa-f]{2,4}|\b(?=[0-9A-Fa-f]*\d)[0-9A-Fa-f]{2,4}h\b|\bR\d{1,3}\b|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b)"
)


class RetrievedDocument(BaseModel):
    """底层检索引擎统一返回的候选切片结构（引擎无关）。"""

    chunk_id: str
    score: float
    payload: dict[str, Any] = Field(default_factory=dict)
    backend: str = "qdrant"


def hardware_tokenize(text: str) -> list[str]:
    """硬件与通信标识符友好型分词器（供 BM25 / Qdrant Sparse / ES hardware_tokens 共享）。

    关键设计：
    1. 保留完整十六进制地址，同时补充去前导零与 h 后缀形式（如 0x0184 -> 0x0184 / 0x184 / 184h）。
    2. 保留完整下划线位域名与告警码（如 rb_pll1_ld_lost / alm_pll_unlock），同时切出子词支持部分匹配。
    3. 保留 R0/R59/R105[1:0] 等短寄存器名及 3GPP 协议编号（如 ts38 / 38104）。
    4. 中文采用 2-gram 切分，兼顾中英混合查询。
    """
    low = text.lower()
    tokens: list[str] = []

    for hx in HEX_RE.findall(low):
        tokens.append(hx)
        val = int(hx, 16)
        norm_hx = f"0x{val:x}"
        if norm_hx != hx:
            tokens.append(norm_hx)
        tokens.append(f"{val:02x}h")

    for h_suf in HEX_SUFFIX_TOKEN_RE.findall(low):
        val = int(h_suf, 16)
        tokens.append(f"{h_suf}h")
        tokens.append(f"0x{val:x}")
        tokens.append(f"0x{val:02x}")

    for reg in REG_RE.findall(low):
        tokens.append(reg)
        if "[" in reg:
            tokens.append(reg.split("[", 1)[0])

    for word in ASCII_WORD_RE.findall(low):
        if len(word) >= 2:
            tokens.append(word)
            if "_" in word:
                for part in word.split("_"):
                    if len(part) >= 2:
                        tokens.append(part)

    for seq in CJK_SEQ_RE.findall(low):
        if len(seq) == 1:
            tokens.append(seq)
        else:
            for i in range(len(seq) - 1):
                tokens.append(seq[i : i + 2])

    return tokens


def rrf_fuse(
    dense_ranked: list[str],
    bm25_ranked: list[str],
    *,
    k: int = 60,
    dense_weight: float = 1.0,
    bm25_weight: float = 1.2,
) -> list[tuple[str, float]]:
    """倒数排名融合算法（Reciprocal Rank Fusion）：无需归一化两路分数即可稳定融合排序。"""
    scores: dict[str, float] = {}
    for rank, cid in enumerate(dense_ranked, start=1):
        scores[cid] = scores.get(cid, 0.0) + dense_weight / (k + rank)
    for rank, cid in enumerate(bm25_ranked, start=1):
        scores[cid] = scores.get(cid, 0.0) + bm25_weight / (k + rank)
    return sorted(scores.items(), key=lambda x: x[1], reverse=True)


def compute_hardware_sparse_vector(text: str, *, is_query: bool = False) -> SparseVector:
    """将硬件分词结果无状态映射为 Qdrant 原生 SparseVector（配合服务端 Modifier.IDF 实现分布式 BM25）。"""
    tokens = hardware_tokenize(text)
    if not tokens:
        return SparseVector(indices=[], values=[])

    counts = Counter(tokens)
    doc_len = len(tokens)
    k1 = 1.2
    b = 0.75
    avgdl = 180.0

    idx_to_val: dict[int, float] = {}
    for tok, tf in counts.items():
        idx = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest(), "little")
        if is_query:
            weight = 1.0 + (0.25 * min(tf - 1, 3))
            if tok.startswith("0x") or "_" in tok or re.match(r"^r\d{1,3}$", tok):
                weight *= 1.65
        else:
            weight = (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (doc_len / avgdl)))
        idx_to_val[idx] = max(idx_to_val.get(idx, 0.0), round(float(weight), 5))

    ordered = sorted(idx_to_val.items())
    return SparseVector(
        indices=[k for k, _ in ordered],
        values=[v for _, v in ordered],
    )


def build_chunk_payload(
    chunk: StructuredChunk,
    *,
    allowed_depts: list[str] | None = None,
    security_level: int | None = None,
    tenant_id: str | None = None,
    ingest_batch_id: str | None = None,
) -> dict[str, Any]:
    """构造跨检索引擎一致的文档切片 Payload（含三角色/部门 ACL、多租户隔离与多模态溯源字段）。"""
    inferred_depts, inferred_level = infer_document_acl(
        chunk.source_file,
        chunk.doc_type,
        chunk.subsystem,
    )
    final_depts = [
        str(d).strip().lower()
        for d in (allowed_depts if allowed_depts is not None else inferred_depts)
        if str(d).strip()
    ]
    final_level = security_level if security_level is not None else inferred_level
    eff_tenant = (
        (tenant_id.strip() or "default")
        if tenant_id is not None
        else ("__shared__" if final_level == 0 else "default")
    )
    payload: dict[str, Any] = {
        "chunk_id": chunk.chunk_id,
        "source_file": chunk.source_file,
        "page": chunk.page,
        "chunk_index": chunk.chunk_index,
        "section_title": chunk.section_title,
        "registers": chunk.registers,
        "has_table": chunk.has_table,
        "doc_type": chunk.doc_type,
        "subsystem": chunk.subsystem,
        "chip_models": chunk.chip_models,
        "source_locator": chunk.source_locator or f"P.{chunk.page}",
        "allowed_depts": final_depts,
        "security_level": final_level,
        "tenant_id": eff_tenant,
        "child_text": chunk.child_text,
        "parent_text": chunk.parent_text,
    }
    if ingest_batch_id:
        payload["ingest_batch_id"] = ingest_batch_id
    # M1.3 三阶多模态扩展字段（若切片携带则透传，向后兼容）
    for extra_attr in ("parse_tier", "image_ref", "bbox", "doc_domain"):
        val = getattr(chunk, extra_attr, None)
        if val is not None and val != "":
            payload[extra_attr] = val
    return payload


@runtime_checkable
class RetrievalStorePort(Protocol):
    """企业级多后端检索引擎统一抽象端口（Elasticsearch 8.x / Qdrant 实现）。"""

    backend_name: str
    collection_name: str
    supports_native_hybrid: bool

    def index_exists(self) -> bool: ...

    def ensure_index(self, vector_dim: int) -> None: ...

    def delete_index(self) -> None: ...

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
    ) -> int: ...

    def delete_source(
        self,
        source_file: str,
        *,
        tenant_id: str | None = None,
        tenant_ids: set[str] | None = None,
        exclude_batch_id: str | None = None,
    ) -> None: ...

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
    ) -> list[RetrievedDocument]: ...

    def count_documents(self) -> int: ...

    def close(self) -> None: ...
