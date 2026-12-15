"""多源异构知识库 RAG（V1/V2/V3 混合检索、Outbox 异步入库、流式问答与 SSE 重放）路由。"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from boardops.api import main as _api
from boardops.api.schemas import (
    KbCollectionCreateRequest,
    RagIngestRequest,
    RagQueryRequest,
    RagV2IngestRequest,
    RagV2QueryRequest,
)
from boardops.auth import can_manage_iam, has_scope
from boardops.integrations.dify import (
    DifyKnowledgeBaseSpec,
    DifyRetrievalRequest,
    build_dify_readonly_openapi,
    execute_dify_retrieval,
    list_dify_knowledge_bases,
    load_dify_workflow_dsl,
)
from boardops.llm.client import is_cloud_provider
from boardops.ops.guardrails import run_input_guardrail
from boardops.ops.quota import QuotaExceededError
from boardops.ops.security import infer_document_acl
from boardops.rag.baseline import IngestReport, RagAnswer
from boardops.rag.kb_service import (
    index_kb_document_file,
    remove_kb_document_chunks,
    slugify_collection,
)
from boardops.rag.multi_format_parser import SUPPORTED_EXTENSIONS

logger = logging.getLogger(__name__)
router = APIRouter(tags=["rag"])


@router.post("/rag/ingest", response_model=IngestReport)
def rag_ingest(req: RagIngestRequest, request: Request) -> IngestReport:
    """扫描 data/datasheets/*.pdf 并写入 Qdrant 向量库（破坏性全局重建仅限主控租户系统运维）。"""
    _api._require_system_operator(request)
    try:
        return _api.get_rag_engine().ingest_directory(
            chunk_size=req.chunk_size,
            chunk_overlap=req.chunk_overlap,
            recreate=req.recreate,
        )
    except Exception as exc:
        logger.exception("RAG V1 ingest failed")
        raise HTTPException(status_code=500, detail="RAG V1 入库失败，请检查服务端日志。") from exc


@router.post("/rag/query", response_model=RagAnswer)
def rag_query(req: RagQueryRequest, request: Request) -> RagAnswer:
    """基于 V1 Baseline RAG 检索（无 Chunk 级 ACL 隔离，故仅限主控租户系统运维调试）。"""
    principal = _api._require_system_operator(request)
    _api._require_scope(principal, "rag")
    _api._enforce_demo_rate_limit(request)
    eff_provider, eff_model = _api._enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.question, redact_for_cloud=is_cloud_provider(eff_provider))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    with (
        _api._acquire_llm_slot(),
        _api._reserve_llm_inflight(principal, max(256, len(guard.redacted_text) // 3 + 256)),
    ):
        try:
            ans = _api.get_rag_engine().query(
                guard.redacted_text,
                top_k=req.top_k,
                provider=eff_provider,
                model=eff_model,
            )
            _api.get_quota_manager().record_usage(
                principal,
                model=ans.model,
                input_tokens=max(128, ans.total_tokens // 2),
                output_tokens=max(64, ans.total_tokens - max(128, ans.total_tokens // 2)),
            )
            return ans
        except Exception as exc:
            logger.exception("RAG V1 query failed")
            raise HTTPException(status_code=500, detail="RAG V1 检索问答失败。") from exc


@router.post("/rag/v2/ingest", response_model=IngestReport)
def rag_v2_ingest(req: RagV2IngestRequest, request: Request) -> IngestReport:
    """V2 全量入库（破坏性全局重建仅限主控租户系统运维）。"""
    _api._require_system_operator(request)
    try:
        return _api.get_rag_v2_engine().ingest_directory(
            max_chunk_chars=req.max_chunk_chars,
            max_table_chars=req.max_table_chars,
            recreate=req.recreate,
        )
    except Exception as exc:
        logger.exception("RAG V2 ingest failed")
        raise HTTPException(status_code=500, detail="RAG V2 全量入库失败。") from exc


@router.post("/rag/v2/sync")
def rag_v2_sync(request: Request, force_recreate: bool = False) -> dict[str, Any]:
    """V2.1/V3 多源异构知识库 SHA-256 增量同步（全局同步仅限主控租户系统运维）。"""
    _api._require_system_operator(request)
    try:
        return (
            _api.get_rag_v2_engine()
            .sync_knowledge_directories(force_rebuild=force_recreate)
            .model_dump(mode="json")
        )
    except Exception as exc:
        logger.exception("RAG V2 sync failed")
        raise HTTPException(status_code=500, detail="RAG V2 增量同步失败。") from exc


@router.post("/rag/v3/retrieve")
def rag_v3_retrieve(req: RagV2QueryRequest, request: Request) -> dict[str, Any]:
    """纯检索端点：强制由可信认证 Principal 派生 ACLContext，并校验 rag Scope。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "rag")
    _api._enforce_demo_rate_limit(request)
    acl = principal.to_acl_context()
    t0 = time.perf_counter()
    try:
        engine = _api.get_rag_v2_engine()
        hits = engine.retrieve(
            req.question,
            top_k=req.top_k,
            use_reranker=req.use_reranker,
            doc_types=req.doc_types,
            subsystems=req.subsystems,
            chip_models=req.chip_models,
            acl_context=acl,
        )
        return {
            "question": req.question,
            "instance_id": _api.get_settings().instance_id,
            "collection": engine.collection,
            "native_hybrid": engine.use_native_hybrid,
            "acl_context": acl.model_dump(),
            "retrieve_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "hits": [h.model_dump(mode="json") for h in hits],
        }
    except Exception as exc:
        logger.exception("RAG V3 retrieve failed")
        raise HTTPException(status_code=500, detail="RAG V3 检索失败。") from exc


@router.post("/rag/v2/documents/upload", status_code=202)
async def upload_rag_document_outbox(
    request: Request,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[str, Form()] = "auto",
    security_level: Annotated[int | None, Form()] = None,
    allowed_depts: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    """异步文档入库入口（非阻塞鉴权/限流、tools:write Scope、租户隔离、流式体积限制与安全级别钳制）。"""
    principal = await anyio.to_thread.run_sync(_api._resolve_principal, request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权上传知识库文档。")
    _api._require_scope(principal, "tools:write")
    await anyio.to_thread.run_sync(_api._enforce_demo_rate_limit, request)

    filename = Path(file.filename or f"doc_{uuid.uuid4().hex[:8]}.txt").name
    if Path(filename).suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文档格式 '{Path(filename).suffix}'，仅支持: {', '.join(SUPPORTED_EXTENSIONS)}",
        )
    raw = await _api._read_upload_bounded(file)
    if not raw:
        raise HTTPException(status_code=400, detail="上传文档为空。")

    settings = _api.get_settings()
    inferred_depts, inferred_level = infer_document_acl(filename, doc_type)
    requested_depts = (
        [d.strip().lower() for d in allowed_depts.split(",") if d.strip()]
        if allowed_depts.strip()
        else inferred_depts
    )
    if principal.role != "platform_admin":
        allowed_scope = {principal.dept.lower(), "public"}
        final_depts = [d for d in requested_depts if d in allowed_scope] or [principal.dept.lower()]
    else:
        final_depts = requested_depts or ["public"]

    requested_level = security_level if security_level is not None else inferred_level
    final_level = max(0, min(principal.security_clearance, int(requested_level)))

    def _stage_and_enqueue() -> tuple[Path, dict[str, Any]]:
        staging_dir = settings.upload_staging_dir.resolve()
        staging_dir.mkdir(parents=True, exist_ok=True)
        staged = (staging_dir / f"{uuid.uuid4().hex[:8]}_{filename}").resolve()
        if not staged.is_relative_to(staging_dir):
            raise ValueError("Invalid upload filename.")
        staged.write_bytes(raw)
        try:
            job = _api.get_trace_store().create_ingest_job_with_outbox(
                filename=filename,
                file_path=str(staged),
                doc_type=doc_type,
                security_level=final_level,
                allowed_depts=final_depts,
                tenant_id=principal.tenant_id,
            )
        except Exception:
            staged.unlink(missing_ok=True)
            raise
        return staged, job

    try:
        staged_path, job_info = await anyio.to_thread.run_sync(_stage_and_enqueue)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.exception("Document upload staging failed")
        raise HTTPException(status_code=503, detail="文档暂存存储不可用，请稍后重试。") from exc
    return {
        **job_info,
        "staged_path": staged_path.name,
        "security_level": final_level,
        "allowed_depts": final_depts,
        "instance_id": settings.instance_id,
    }


@router.get("/rag/v2/ingest-jobs")
def list_rag_ingest_jobs(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    """只读查询异步文档入库 Outbox / DLQ 任务列表（仅管理员，按租户隔离且隐藏内部磁盘路径）。"""
    principal = _api._require_admin(request)
    jobs = _api.get_trace_store().list_ingest_jobs(
        limit=min(max(1, limit), 200), tenant_id=principal.tenant_id
    )
    for item in jobs:
        item.pop("file_path", None)
    return jobs


@router.get("/rag/v2/ingest-jobs/{job_id}")
def get_rag_ingest_job(job_id: str, request: Request) -> dict[str, Any]:
    """查询异步文档入库任务状态（仅管理员，按租户隔离且隐藏内部磁盘路径）。"""
    principal = _api._require_admin(request)
    job = _api.get_trace_store().get_ingest_job(job_id, tenant_id=principal.tenant_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Ingest job '{job_id}' not found.")
    job.pop("file_path", None)
    return job


# ==================== v7.0 Phase 2 知识库集合与文档完整 CRUD（支持即时索引与 Dify 联动） ====================


@router.get("/knowledge/collections")
def list_knowledge_collections(request: Request) -> dict[str, Any]:
    """列出当前租户自定义知识库集合及内置知识库域（需要 rag 作用域）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "rag")
    store = _api.get_trace_store()
    collections = store.list_kb_collections(tenant_id=principal.tenant_id)
    return {
        "collections": collections,
        "supported_extensions": list(SUPPORTED_EXTENSIONS),
        "can_write": (
            principal.role in ("engineer", "oncall_admin", "platform_admin")
            and has_scope(principal, "tools:write")
        ),
    }


@router.post("/knowledge/collections")
def create_knowledge_collection(
    req: KbCollectionCreateRequest,
    request: Request,
) -> dict[str, Any]:
    """创建租户自定义知识库集合（自动生成唯一 Dify knowledge_id slug，强制安全密级钳制）。"""
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权创建知识库集合。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)

    store = _api.get_trace_store()
    raw_slug = (req.slug or "").strip() or req.name.strip()
    slug = slugify_collection(raw_slug)
    if store.get_kb_collection_by_slug(slug, tenant_id=principal.tenant_id) is not None:
        slug = f"{slug[:38]}-{uuid.uuid4().hex[:6]}"

    requested_depts = [d.strip().lower() for d in req.allowed_depts if d.strip()] or ["public"]
    if principal.role != "platform_admin":
        allowed_scope = {principal.dept.lower(), "public"}
        final_depts = [d for d in requested_depts if d in allowed_scope] or [principal.dept.lower()]
    else:
        final_depts = requested_depts
    final_level = max(0, min(principal.security_clearance, int(req.default_security_level)))

    col_id = f"col_{uuid.uuid4().hex[:10]}"
    return store.upsert_kb_collection(
        collection_id=col_id,
        tenant_id=principal.tenant_id,
        slug=slug,
        name=req.name.strip(),
        description=req.description.strip(),
        default_security_level=final_level,
        allowed_depts=final_depts,
        created_by=principal.user_id,
    )


@router.delete("/knowledge/collections/{collection_id}")
def delete_knowledge_collection(collection_id: str, request: Request) -> dict[str, Any]:
    """删除自定义知识库集合及其全部文档切片与落盘文件。"""
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权删除知识库集合。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)

    store = _api.get_trace_store()
    col = store.get_kb_collection(collection_id, tenant_id=principal.tenant_id)
    if col is None:
        raise HTTPException(status_code=404, detail=f"Collection '{collection_id}' not found.")
    if principal.role == "engineer" and col.get("created_by") != principal.user_id:
        raise HTTPException(status_code=403, detail="仅集合创建者或管理员可删除该知识库集合。")

    docs = store.list_kb_documents(
        tenant_id=principal.tenant_id,
        collection_id=collection_id,
        limit=500,
        include_storage_path=True,
    )
    rag_engine = _api.get_rag_v2_engine()
    for doc in docs:
        remove_kb_document_chunks(
            logical_source_file=str(doc["logical_source_file"]),
            rag_engine=rag_engine,
            tenant_id=principal.tenant_id,
        )
        sp = str(doc.get("storage_path") or "").strip()
        if sp:
            try:
                Path(sp).unlink(missing_ok=True)
            except OSError:
                pass
    store.delete_kb_collection(collection_id, tenant_id=principal.tenant_id)
    return {"deleted": True, "collection_id": collection_id, "removed_documents": len(docs)}


@router.get("/knowledge/documents")
def list_knowledge_documents(
    request: Request,
    collection_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """列出当前用户有权可见的知识库文档（按安全密级与部门 ACL 过滤）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "rag")
    docs = _api.get_trace_store().list_kb_documents(
        tenant_id=principal.tenant_id,
        collection_id=collection_id or None,
        limit=min(max(1, limit), 500),
        include_storage_path=False,
    )
    if principal.role == "platform_admin":
        return docs
    user_dept = principal.dept.lower()
    visible: list[dict[str, Any]] = []
    for d in docs:
        if int(d.get("security_level", 0)) > principal.security_clearance:
            continue
        depts = {str(x).lower() for x in (d.get("allowed_depts") or ["public"])}
        if "public" in depts or "*" in depts or user_dept in depts or d.get("uploaded_by") == principal.user_id:
            visible.append(d)
    return visible


@router.post("/knowledge/documents/upload")
async def upload_knowledge_document(
    request: Request,
    file: Annotated[UploadFile, File()],
    collection_id: Annotated[str, Form()] = "",
    security_level: Annotated[int | None, Form()] = None,
    allowed_depts: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    """BYOD 知识库文档直传与即时切片索引（支持 PDF/MD/DOCX/XLSX/CSV/YAML/RST/TXT，自动 ACL 钳制）。"""
    principal = await anyio.to_thread.run_sync(_api._resolve_principal, request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权上传知识库文档。")
    _api._require_scope(principal, "tools:write")
    await anyio.to_thread.run_sync(_api._enforce_demo_rate_limit, request)

    raw_name = Path(file.filename or f"doc_{uuid.uuid4().hex[:8]}.md").name
    ext = Path(raw_name).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文档格式 '{ext}'，支持: {', '.join(SUPPORTED_EXTENSIONS)}",
        )
    raw_bytes = await _api._read_upload_bounded(file)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传文档为空。")

    store = _api.get_trace_store()
    settings = _api.get_settings()

    def _ensure_collection_and_index() -> dict[str, Any]:
        eff_col_id = collection_id.strip()
        col: dict[str, Any] | None = None
        if eff_col_id:
            col = store.get_kb_collection(eff_col_id, tenant_id=principal.tenant_id)
            if col is None:
                raise KeyError(f"知识库集合 '{eff_col_id}' 不存在。")
        else:
            existing_cols = store.list_kb_collections(tenant_id=principal.tenant_id)
            if existing_cols:
                col = existing_cols[0]
                eff_col_id = str(col["collection_id"])
            else:
                eff_col_id = f"col_{uuid.uuid4().hex[:10]}"
                col = store.upsert_kb_collection(
                    collection_id=eff_col_id,
                    tenant_id=principal.tenant_id,
                    slug="default-workspace-kb",
                    name="默认工程知识库",
                    description="上传的团队 SOP、设计文档与技术手册集合",
                    default_security_level=0,
                    allowed_depts=["public"],
                    created_by=principal.user_id,
                )

        inferred_depts, inferred_level = infer_document_acl(raw_name, "auto")
        req_depts = (
            [d.strip().lower() for d in allowed_depts.split(",") if d.strip()]
            if allowed_depts.strip()
            else (list(col.get("allowed_depts") or []) or inferred_depts)
        )
        if principal.role != "platform_admin":
            allowed_scope = {principal.dept.lower(), "public"}
            final_depts = [d for d in req_depts if d in allowed_scope] or [principal.dept.lower()]
        else:
            final_depts = req_depts or ["public"]

        req_level = (
            security_level
            if security_level is not None
            else int(col.get("default_security_level", inferred_level))
        )
        final_level = max(0, min(principal.security_clearance, int(req_level)))

        doc_id = f"doc_{uuid.uuid4().hex[:10]}"
        safe_tenant = re.sub(r"[^A-Za-z0-9._-]+", "_", principal.tenant_id)[:48] or "default"
        safe_fname = re.sub(r"[^A-Za-z0-9._\u4e00-\u9fff-]+", "_", raw_name).strip("._") or f"{doc_id}{ext}"
        if not safe_fname.lower().endswith(ext):
            safe_fname = f"{safe_fname}{ext}"

        kb_dir = (settings.upload_staging_dir.resolve() / "kb" / safe_tenant / eff_col_id).resolve()
        kb_dir.mkdir(parents=True, exist_ok=True)
        stored_path = (kb_dir / f"{doc_id}_{safe_fname}").resolve()
        if not stored_path.is_relative_to(kb_dir):
            raise ValueError("非法文档存储路径。")
        stored_path.write_bytes(raw_bytes)

        digest = hashlib.sha256(raw_bytes).hexdigest()
        logical_source = f"{col['slug']}/{raw_name}"
        try:
            idx_res = index_kb_document_file(
                file_path=stored_path,
                logical_source_file=logical_source,
                rag_engine=_api.get_rag_v2_engine(),
                allowed_depts=final_depts,
                security_level=final_level,
                tenant_id=principal.tenant_id,
            )
            doc_rec = store.upsert_kb_document(
                doc_id=doc_id,
                tenant_id=principal.tenant_id,
                collection_id=eff_col_id,
                filename=raw_name,
                logical_source_file=logical_source,
                content_type=(file.content_type or "").split(";", 1)[0].strip(),
                byte_size=len(raw_bytes),
                sha256=digest,
                security_level=final_level,
                allowed_depts=final_depts,
                status=idx_res["status"],
                chunk_count=idx_res["chunk_count"],
                index_mode=idx_res["index_mode"],
                error_message="",
                storage_path=str(stored_path),
                uploaded_by=principal.user_id,
            )
            return {"document": doc_rec, "collection": col, "indexing": idx_res}
        except ValueError:
            stored_path.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001
            doc_rec = store.upsert_kb_document(
                doc_id=doc_id,
                tenant_id=principal.tenant_id,
                collection_id=eff_col_id,
                filename=raw_name,
                logical_source_file=logical_source,
                content_type=(file.content_type or "").split(";", 1)[0].strip(),
                byte_size=len(raw_bytes),
                sha256=digest,
                security_level=final_level,
                allowed_depts=final_depts,
                status="failed",
                chunk_count=0,
                index_mode="",
                error_message=str(exc)[:300],
                storage_path=str(stored_path),
                uploaded_by=principal.user_id,
            )
            return {
                "document": doc_rec,
                "collection": col,
                "indexing": {"status": "failed", "error_message": str(exc)[:300]},
            }

    try:
        return await anyio.to_thread.run_sync(_ensure_collection_and_index)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/knowledge/documents/{doc_id}/reindex")
def reindex_knowledge_document(doc_id: str, request: Request) -> dict[str, Any]:
    """对已上传的知识库文档重新执行切片与增量索引。"""
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权重建文档索引。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)

    store = _api.get_trace_store()
    doc = store.get_kb_document(doc_id, tenant_id=principal.tenant_id, include_storage_path=True)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found.")
    sp = Path(str(doc.get("storage_path") or ""))
    if not sp.is_file():
        raise HTTPException(status_code=404, detail="文档源文件已不存在，请重新上传。")
    try:
        idx_res = index_kb_document_file(
            file_path=sp,
            logical_source_file=str(doc["logical_source_file"]),
            rag_engine=_api.get_rag_v2_engine(),
            allowed_depts=list(doc.get("allowed_depts") or ["public"]),
            security_level=int(doc.get("security_level", 0)),
            tenant_id=principal.tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    updated = store.upsert_kb_document(
        doc_id=doc_id,
        tenant_id=principal.tenant_id,
        collection_id=str(doc["collection_id"]),
        filename=str(doc["filename"]),
        logical_source_file=str(doc["logical_source_file"]),
        content_type=str(doc.get("content_type") or ""),
        byte_size=int(doc.get("byte_size") or 0),
        sha256=str(doc.get("sha256") or ""),
        security_level=int(doc.get("security_level", 0)),
        allowed_depts=list(doc.get("allowed_depts") or ["public"]),
        status=idx_res["status"],
        chunk_count=idx_res["chunk_count"],
        index_mode=idx_res["index_mode"],
        error_message="",
        storage_path=str(sp),
        uploaded_by=str(doc.get("uploaded_by") or principal.user_id),
    )
    return {"document": updated, "indexing": idx_res}


@router.delete("/knowledge/documents/{doc_id}")
def delete_knowledge_document(doc_id: str, request: Request) -> dict[str, Any]:
    """删除单份知识库文档、清理对应向量/BM25 切片与源文件并刷新知识库版本。"""
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权删除知识库文档。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)

    store = _api.get_trace_store()
    doc = store.get_kb_document(doc_id, tenant_id=principal.tenant_id, include_storage_path=True)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found.")
    if principal.role == "engineer" and doc.get("uploaded_by") != principal.user_id:
        raise HTTPException(status_code=403, detail="仅文档上传者或管理员可删除该文档。")

    removed_chunks = remove_kb_document_chunks(
        logical_source_file=str(doc["logical_source_file"]),
        rag_engine=_api.get_rag_v2_engine(),
        tenant_id=principal.tenant_id,
    )
    sp = str(doc.get("storage_path") or "").strip()
    if sp:
        try:
            Path(sp).unlink(missing_ok=True)
        except OSError:
            pass
    store.delete_kb_document(doc_id, tenant_id=principal.tenant_id)
    return {"deleted": True, "doc_id": doc_id, "removed_chunks": removed_chunks}


@router.post("/rag/v2/query", response_model=RagAnswer)
def rag_v2_query(req: RagV2QueryRequest, request: Request) -> RagAnswer:
    """基于 V2.1/V3 多源混合 RAG（强制可信身份 ACL + Scope + 配额 + 出云 DLP 脱敏 + 多维隔离缓存）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "rag")
    _api._enforce_demo_rate_limit(request)
    eff_provider, eff_model = _api._enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.question, redact_for_cloud=is_cloud_provider(eff_provider))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    safe_q = guard.redacted_text
    acl = principal.to_acl_context()

    with (
        _api._acquire_llm_slot(),
        _api._reserve_llm_inflight(principal, max(256, len(safe_q) // 3 + 256)),
    ):
        try:
            ans = _api.get_rag_v2_engine().query(
                safe_q,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=eff_provider,
                model=eff_model,
                acl_context=acl,
            )
            if not ans.cache_hit:
                in_tok = (
                    max(64, ans.total_tokens // 2)
                    if ans.total_tokens
                    else max(64, len(safe_q) // 3)
                )
                out_tok = (
                    max(32, ans.total_tokens - in_tok)
                    if ans.total_tokens
                    else max(32, len(ans.answer) // 3)
                )
                _api.get_quota_manager().record_usage(
                    principal,
                    model=ans.model,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                )
            ans.trace_id = _api.get_trace_store().save_trace(
                endpoint="/rag/v2/query",
                provider=ans.provider,
                model=ans.model,
                latency_ms=ans.retrieve_ms + ans.generate_ms,
                total_tokens=ans.total_tokens,
                cache_hit=ans.cache_hit,
                input_summary=safe_q,
                output_summary=ans.answer,
                detail={"citations": [f"{c.source_file} P.{c.page}" for c in ans.citations]},
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
            )
            return ans
        except Exception as exc:
            logger.exception("RAG V2 query failed")
            raise HTTPException(
                status_code=500, detail="RAG V2 问答失败，请检查服务端日志。"
            ) from exc


@router.post("/rag/v2/query/stream")
def rag_v2_query_stream(req: RagV2QueryRequest, request: Request) -> StreamingResponse:
    """SSE 真流式 V2.1/V3 RAG 问答接口：强制可信 Principal ACL、Scope、配额、出云 DLP 与前置并发槽位获取。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "rag")
    _api._enforce_demo_rate_limit(request)
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = _api.get_redis_layer()

    is_replay = bool(last_event_id and req.run_id)
    if is_replay and req.run_id:
        if not redis_layer.verify_sse_owner(
            req.run_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            is_admin=can_manage_iam(principal),
        ):
            raise HTTPException(status_code=403, detail="无权续传其他用户的 SSE 流。")
        run_id = req.run_id
        eff_provider, eff_model = _api._resolve_effective_provider_model(req.provider, req.model)
        safe_q = req.question
    else:
        eff_provider, eff_model = _api._enforce_llm_budget(
            principal, req.model, provider=req.provider
        )
        guard = run_input_guardrail(req.question, redact_for_cloud=is_cloud_provider(eff_provider))
        if guard.blocked:
            raise HTTPException(status_code=400, detail=guard.reason)
        safe_q = guard.redacted_text
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        redis_layer.register_sse_owner(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id
        )
    acl = principal.to_acl_context()

    slot_lock = threading.Lock()
    slot_held = False
    cancel_token = None
    if not is_replay:
        _api._acquire_llm_slot_now()
        slot_held = True
        cancel_token = _api.get_cancel_registry().create(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id
        )

    def _release_slot() -> None:
        nonlocal slot_held
        with slot_lock:
            if slot_held:
                slot_held = False
                _api._LLM_SEMAPHORE.release()

    def _event_gen():
        nonlocal slot_held
        done_billed = False
        started_llm = False
        cache_hit_flag = False
        streamed_chars = 0
        seen_model = eff_model
        est_reserve = max(256, len(safe_q) // 3 + 128)
        reserve_day: str | None = None
        reserved_toks = 0
        try:
            if is_replay:
                replayed = redis_layer.replay_sse_events(run_id, last_event_id=last_event_id)
                for frame in replayed:
                    yield _api._format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

            try:
                reserve_day, reserved_toks = _api.get_quota_manager().check_and_reserve_inflight(
                    principal, est_reserve
                )
            except QuotaExceededError as qerr:
                yield _api._format_sse(
                    "error", {"event": "error", "code": 429, "message": str(qerr)}
                )
                return

            started_llm = True
            for item in _api.get_rag_v2_engine().query_stream(
                safe_q,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=eff_provider,
                model=eff_model,
                acl_context=acl,
            ):
                if cancel_token is not None and cancel_token.is_cancelled():
                    break
                ev = item["event"]
                item["run_id"] = run_id
                if item.get("model"):
                    seen_model = str(item["model"])
                if item.get("cache_hit"):
                    cache_hit_flag = True
                if ev == "token":
                    streamed_chars += len(str(item.get("delta") or ""))
                if ev == "done":
                    if not item.get("cache_hit"):
                        ans_txt = str(item.get("answer", ""))
                        _api.get_quota_manager().record_usage(
                            principal,
                            model=str(item.get("model") or seen_model),
                            input_tokens=max(64, len(safe_q) // 3),
                            output_tokens=max(32, len(ans_txt) // 3),
                        )
                    done_billed = True
                    tid = _api.get_trace_store().save_trace(
                        endpoint="/rag/v2/query/stream",
                        provider=str(item.get("provider", "local")),
                        model=str(item.get("model", "")),
                        latency_ms=float(item.get("retrieve_ms", 0))
                        + float(item.get("generate_ms", 0)),
                        cache_hit=bool(item.get("cache_hit", False)),
                        input_summary=safe_q,
                        output_summary=str(item.get("answer", "")),
                        detail={"ttft_ms": item.get("ttft_ms", 0), "run_id": run_id},
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                    )
                    item["trace_id"] = tid
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _api._format_sse(ev, item, event_id=ev_id)
        except HTTPException as exc:
            yield _api._format_sse(
                "error", {"event": "error", "code": exc.status_code, "message": exc.detail}
            )
        except Exception:
            logger.exception("RAG v2 SSE stream failed (run_id=%s)", run_id)
            yield _api._format_sse(
                "error",
                {"event": "error", "code": 500, "message": "流式检索生成异常，请稍后重试。"},
            )
        finally:
            if reserve_day is not None and reserved_toks > 0:
                _api.get_quota_manager().release_inflight(principal, reserved_toks, day=reserve_day)
            if not done_billed and not cache_hit_flag and (started_llm or streamed_chars > 0):
                try:
                    _api.get_quota_manager().record_usage(
                        principal,
                        model=seen_model,
                        input_tokens=max(64, len(safe_q) // 3),
                        output_tokens=max(16, streamed_chars // 3),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Fallback RAG SSE billing skipped: %s", exc)
            if cancel_token is not None:
                _api.get_cancel_registry().release(run_id)
            _release_slot()

    return _api._ManagedStreamingResponse(
        _event_gen(),
        on_close=_release_slot,
        on_disconnect=(
            None
            if is_replay
            else lambda: _api.get_cancel_registry().cancel(
                run_id, tenant_id=principal.tenant_id, user_id=principal.user_id, is_admin=True
            )
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


@router.get("/streams/{run_id}/replay")
def replay_sse_stream(
    run_id: str,
    request: Request,
    last_event_id: str = "",
) -> StreamingResponse:
    """SSE 断线重连补发端点：强制校验流归属权，严禁跨用户窃听 SSE 帧。"""
    principal = _api._resolve_principal(request)
    if not (has_scope(principal, "chat") or has_scope(principal, "rag")):
        raise HTTPException(
            status_code=403, detail="当前令牌缺少 chat 或 rag 作用域，无权续传 SSE 流。"
        )
    _api._enforce_demo_rate_limit(request)
    redis_layer = _api.get_redis_layer()
    if not redis_layer.verify_sse_owner(
        run_id,
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        is_admin=can_manage_iam(principal),
    ):
        raise HTTPException(status_code=403, detail="无权重放其他用户或不存在归属记录的 SSE 流。")
    cursor = request.headers.get("last-event-id", "").strip() or last_event_id.strip() or "0-0"
    events = redis_layer.replay_sse_events(run_id, last_event_id=cursor)

    def _replay_gen():
        cur_id = cursor
        saw_terminal = False
        for frame in events:
            cur_id = str(frame.get("id") or cur_id)
            if frame.get("event") in ("done", "error"):
                saw_terminal = True
            yield _api._format_sse(frame["event"], frame["data"], event_id=frame["id"])
        # 若流尚未到达终态且在跑，短窗追尾后续新发布帧，支持真实断线续传
        if (
            not saw_terminal
            and redis_layer.enabled
            and _api.get_cancel_registry().get(run_id) is not None
        ):
            deadline = time.monotonic() + 12.0
            idle_since = time.monotonic()
            while time.monotonic() < deadline and not saw_terminal:
                time.sleep(0.25)
                more = redis_layer.replay_sse_events(run_id, last_event_id=cur_id)
                if more:
                    idle_since = time.monotonic()
                    for frame in more:
                        cur_id = str(frame.get("id") or cur_id)
                        if frame.get("event") in ("done", "error"):
                            saw_terminal = True
                        yield _api._format_sse(frame["event"], frame["data"], event_id=frame["id"])
                elif (
                    _api.get_cancel_registry().get(run_id) is None
                    or (time.monotonic() - idle_since) > 3.0
                ):
                    break

    return StreamingResponse(
        _replay_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
            "X-Replayed-Count": str(len(events)),
        },
    )


@router.post("/integrations/dify/retrieval")
def dify_external_knowledge_retrieval(
    req: DifyRetrievalRequest,
    request: Request,
) -> Any:
    """Dify 官方 External Knowledge API 兼容端点（Fail-Closed 鉴权 + 服务端强制 Chunk 级 ACL + 1001/1002/2001 错误契约）。"""
    raw_auth = request.headers.get("authorization")
    cookie_tok = (request.cookies.get("boardops_token") or "").strip()
    token = ""
    if raw_auth is not None:
        stripped = raw_auth.strip()
        if not stripped.lower().startswith("bearer ") or not stripped[7:].strip():
            return JSONResponse(
                status_code=401,
                content={
                    "error_code": 1001,
                    "error_msg": "Invalid Authorization header format. Expected 'Bearer <api-key>' format.",
                },
            )
        token = stripped[7:].strip()
    elif cookie_tok:
        token = cookie_tok
    else:
        return JSONResponse(
            status_code=401,
            content={
                "error_code": 1001,
                "error_msg": "Missing Authorization header. Expected 'Bearer <api-key>' format.",
            },
        )

    principal = _api.get_auth_service().authenticate_token(token)
    if principal is None:
        return JSONResponse(
            status_code=401,
            content={
                "error_code": 1002,
                "error_msg": "Authorization failed: invalid, expired, or revoked Bearer token.",
            },
        )
    if not has_scope(principal, "rag"):
        return JSONResponse(
            status_code=403,
            content={
                "error_code": 1002,
                "error_msg": "Authorization failed: token lacks required 'rag' scope.",
            },
        )

    _api._enforce_demo_rate_limit(request)
    acl = principal.to_acl_context()
    store = _api.get_trace_store()
    custom_spec: DifyKnowledgeBaseSpec | None = None
    allowed_sources: set[str] | None = None
    col = store.get_kb_collection_by_slug(req.knowledge_id.strip(), tenant_id=principal.tenant_id)
    if col is not None:
        custom_spec = DifyKnowledgeBaseSpec(
            knowledge_id=str(col["slug"]),
            display_name=str(col["name"]),
            description=str(col.get("description") or ""),
            doc_types=None,
            default_use_reranker=False,
        )
        col_docs = store.list_kb_documents(
            tenant_id=principal.tenant_id,
            collection_id=str(col["collection_id"]),
            limit=500,
        )
        allowed_sources = {str(d["logical_source_file"]) for d in col_docs}
    t0 = time.perf_counter()
    try:
        summary, resp = execute_dify_retrieval(
            req,
            rag_engine=_api.get_rag_v2_engine(),
            acl_context=acl,
            use_reranker=False,
            custom_spec=custom_spec,
            allowed_source_files=allowed_sources,
        )
    except KeyError:
        return JSONResponse(
            status_code=404,
            content={
                "error_code": 2001,
                "error_msg": f"Knowledge base '{req.knowledge_id}' does not exist.",
            },
        )
    except Exception:
        logger.exception("Dify external knowledge retrieval failed (kb=%s)", req.knowledge_id)
        return JSONResponse(
            status_code=500,
            content={
                "error_code": 5000,
                "error_msg": "External knowledge retrieval failed on backend.",
            },
        )

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    try:
        _api.get_trace_store().save_trace(
            endpoint="/integrations/dify/retrieval",
            provider="dify-bridge",
            model=summary.knowledge_id,
            latency_ms=latency_ms,
            input_summary=req.query[:240],
            output_summary=f"kb={summary.knowledge_id} returned={summary.returned_count}/{summary.raw_hit_count}",
            detail={
                "knowledge_id": summary.knowledge_id,
                "top_k": req.retrieval_setting.top_k,
                "score_threshold": req.retrieval_setting.score_threshold,
                "acl_clearance": acl.security_clearance,
                "acl_dept": acl.user_dept,
            },
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Dify retrieval audit trace skipped: %s", exc)
    return resp.model_dump(mode="json")


@router.get("/integrations/dify/knowledge-bases")
def get_dify_knowledge_bases(request: Request) -> dict[str, Any]:
    """列出可接入 Dify 的受控虚拟知识库及当前认证主体的有效 ACL 视角。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "rag")
    acl = principal.to_acl_context()
    custom_cols = _api.get_trace_store().list_kb_collections(tenant_id=principal.tenant_id)
    return {
        "endpoint_path": "/integrations/dify/retrieval",
        "caller": {
            "username": principal.username,
            "role": principal.role,
            "dept": acl.user_dept,
            "tenant_id": acl.tenant_id,
            "security_clearance": acl.security_clearance,
        },
        "knowledge_bases": list_dify_knowledge_bases(custom_collections=custom_cols),
    }


@router.get("/integrations/dify/openapi.json")
def get_dify_readonly_openapi_schema(request: Request) -> dict[str, Any]:
    """导出严格只读 Dify Custom Tool OpenAPI 3.1.0 契约（排除全部高危写端点）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "tools:read")
    base_url = str(request.base_url).rstrip("/")
    return build_dify_readonly_openapi(server_url=base_url)


@router.get("/integrations/dify/workflow-dsl")
def get_dify_workflow_dsl(request: Request) -> dict[str, Any]:
    """返回可直接导入 Dify 的双轨排障 Chatflow DSL YAML 与 Tier-1/Tier-2 路由治理边界表。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "tools:read")
    return load_dify_workflow_dsl()
