"""知识库集合与文档 CRUD 服务：直连 HybridRAGv2 增量入库/删源，并在离线无向量模型时自动降级 BM25 词法索引。"""

from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path
from typing import Any

from boardops.rag.multi_format_parser import parse_file_to_chunks

logger = logging.getLogger(__name__)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")


def slugify_collection(raw: str) -> str:
    """将集合名称转换为稳定合法的 Dify knowledge_id slug（如 kb-my-sop）。"""
    lowered = (raw or "").strip().lower()
    ascii_part = _SLUG_CLEAN_RE.sub("-", lowered).strip("-")
    if len(ascii_part) >= 3:
        return ascii_part[:48]
    return f"kb-{uuid.uuid4().hex[:8]}"


def index_kb_document_file(
    *,
    file_path: Path,
    logical_source_file: str,
    rag_engine: Any,
    allowed_depts: list[str],
    security_level: int,
    tenant_id: str,
) -> dict[str, Any]:
    """将上传文档即时切片并索引进 HybridRAGv2（向量引擎不可用时无缝降级至 BM25 词法索引 + ACL）。"""
    try:
        res = rag_engine.ingest_single_file_v3(
            file_path,
            allowed_depts=allowed_depts,
            security_level=security_level,
            tenant_id=tenant_id,
            logical_source_file=logical_source_file,
        )
        return {
            "status": "indexed",
            "chunk_count": int(res.get("chunk_count") or 0),
            "index_mode": str(res.get("index_mode") or "hybrid"),
            "kb_version": int(res.get("kb_version") or 1),
            "error_message": "",
        }
    except ValueError:
        raise
    except Exception as exc:
        logger.warning(
            "Dense vector ingest unavailable for '%s' (%s); falling back to BM25 lexical+ACL indexing.",
            logical_source_file,
            exc,
        )
        _pages, chunks = parse_file_to_chunks(
            file_path,
            logical_source_file=logical_source_file,
            enable_cascading_pdf=False,
        )
        if not chunks:
            raise ValueError(f"文档 '{logical_source_file}' 解析后未产出有效文本切片。") from exc
        for c in chunks:
            c.source_file = logical_source_file
            c.chunk_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"boardops-v3:{tenant_id}:{logical_source_file}:{c.source_locator or c.page}:{c.chunk_index}",
                )
            )
        rag_engine.bm25.load_if_exists()
        rag_engine.bm25.upsert_source_chunks(
            logical_source_file,
            chunks,
            allowed_depts=allowed_depts,
            security_level=security_level,
            tenant_id=tenant_id,
        )
        rag_engine.bm25.finalize_incremental()
        kb_version = (
            rag_engine._bump_kb_version_and_invalidate()
            if hasattr(rag_engine, "_bump_kb_version_and_invalidate")
            else 1
        )
        return {
            "status": "indexed",
            "chunk_count": len(chunks),
            "index_mode": "bm25_lexical_fallback",
            "kb_version": int(kb_version),
            "error_message": "",
        }


def remove_kb_document_chunks(
    *,
    logical_source_file: str,
    rag_engine: Any,
    tenant_id: str,
) -> int:
    """从向量库与 BM25 索引中增量移除指定文档切片并刷新知识库版本号。"""
    removed = 0
    try:
        if hasattr(rag_engine, "_delete_qdrant_source"):
            rag_engine._delete_qdrant_source(logical_source_file, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Vector store delete_source skipped for %s: %s", logical_source_file, exc)
    try:
        rag_engine.bm25.load_if_exists()
        removed = int(
            rag_engine.bm25.delete_source(logical_source_file, tenant_ids={tenant_id}) or 0
        )
        rag_engine.bm25.finalize_incremental()
    except Exception as exc:  # noqa: BLE001
        logger.debug("BM25 delete_source skipped for %s: %s", logical_source_file, exc)
    try:
        if hasattr(rag_engine, "_bump_kb_version_and_invalidate"):
            rag_engine._bump_kb_version_and_invalidate()
    except Exception as exc:  # noqa: BLE001
        logger.debug("KB version bump after delete skipped: %s", exc)
    return removed
