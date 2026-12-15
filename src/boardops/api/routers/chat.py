"""统一多轮对话 SSE 流、会话 CRUD/分叉/事件账本、隔离工作区文件与对话内 HITL 审批路由。"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import anyio
from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse

from boardops.api import main as _api
from boardops.api.schemas import (
    ChatSessionCreateRequest,
    ChatSessionForkRequest,
    ChatSessionRenameRequest,
    ChatStreamRequest,
    InChatApprovalRequest,
    MessageFeedbackRequest,
)
from boardops.auth import Principal, can_manage_iam
from boardops.harness.context import build_context_telemetry
from boardops.harness.sandbox import resolve_jailed_path, resolve_jailed_workspace_root
from boardops.llm.client import ProviderName
from boardops.ops.quota import QuotaExceededError
from boardops.tools.log_inspector import inspect_log_bundle
from boardops.tools.log_upload import safe_extract_log_upload

logger = logging.getLogger(__name__)
router = APIRouter(tags=["chat-workspace"])


def _resolve_principal_workspace_dir(
    principal: Principal,
    session_id: str,
    *,
    create: bool = True,
) -> Path:
    cfg = _api.get_settings()
    base = (
        Path(tempfile.gettempdir()) / "boardops_workspaces"
        if cfg.demo_mode
        else cfg.workspace_sandbox_dir
    )
    clean_sid = (session_id or "default").strip() or "default"
    if len(clean_sid) > 128 or "\x00" in clean_sid:
        raise HTTPException(status_code=400, detail="非法 session_id。")
    owner_uid = principal.user_id
    if clean_sid != "default":
        store = _api.get_trace_store()
        same_tenant_sess = store.get_chat_session(
            clean_sid,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role="platform_admin",
        )
        if same_tenant_sess is not None:
            sess_owner = str(same_tenant_sess.get("owner_user_id") or "")
            if (
                sess_owner
                and sess_owner != principal.user_id
                and principal.role != "platform_admin"
            ):
                raise HTTPException(status_code=404, detail="工作区会话不存在或无权访问。")
            owner_uid = sess_owner or principal.user_id
    return resolve_jailed_workspace_root(
        base,
        tenant_id=principal.tenant_id,
        user_id=owner_uid,
        session_id=clean_sid,
        create=create,
    )


def _has_symlink_component(root: Path, rel_path: str) -> bool:
    cur = root
    for part in Path(rel_path.strip()).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


@router.get("/chat/sessions")
def list_chat_sessions(
    request: Request,
    limit: int = 50,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    """查询当前已认证用户本人的持久化多轮对话列表（支持按 project_id 过滤，严格按 tenant_id + owner_user_id / PG RLS 隔离）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    return _api.get_trace_store().list_chat_sessions(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
        project_id=project_id,
    )


@router.post("/chat/sessions")
def create_chat_session(req: ChatSessionCreateRequest, request: Request) -> dict[str, Any]:
    """创建一个归属于当前 Principal 的新多轮对话会话（可选绑定至指定项目工作区）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    acl = principal.to_acl_context()
    plugins = _api._filter_permitted_plugins_with_mcp(principal, req.enabled_plugins)
    sid = f"sess_{uuid.uuid4().hex[:10]}"
    return _api.get_trace_store().upsert_chat_session(
        session_id=sid,
        title=req.title or "新对话",
        enabled_plugins=plugins,
        model_provider=req.model_provider,
        model_name=req.model_name or _api.get_settings().resolve_default_model(req.model_provider),
        acl=acl.model_dump(),
        project_id=(req.project_id or "").strip() or None,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )


@router.get("/chat/sessions/{session_id}/messages")
def get_chat_session_messages(session_id: str, request: Request) -> dict[str, Any]:
    """恢复指定多轮会话的历史消息与遥测（严格校验租户、归属权与 PG RLS，跨用户返回 404）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    store = _api.get_trace_store()
    session = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if session is None:
        raise HTTPException(
            status_code=404, detail=f"Session '{session_id}' not found or forbidden."
        )
    messages = store.list_chat_messages(
        session_id,
        limit=120,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    history = store.get_trimmed_history(
        session_id,
        max_chars=3600,
        max_recent_turns=10,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    reg = _api.get_plugin_registry()
    prefix, prefix_hash = reg.build_stable_kv_prefix(session.get("enabled_plugins"))
    last_in_toks = 0
    last_cached_toks = 0
    accum_skills: list[str] = []
    for m in messages:
        meta_obj = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        mt = meta_obj.get("context_telemetry") if isinstance(meta_obj, dict) else None
        cand_skills: list[Any] = []
        if isinstance(mt, dict) and isinstance(mt.get("loaded_skills"), list):
            cand_skills.extend(mt["loaded_skills"])
        if isinstance(meta_obj.get("loaded_skills"), list):
            cand_skills.extend(meta_obj["loaded_skills"])
        for sk in cand_skills:
            s_str = str(sk).strip()
            if s_str and s_str not in accum_skills:
                accum_skills.append(s_str)
    for m in reversed(messages):
        mt = (
            (m.get("meta") or {}).get("context_telemetry")
            if isinstance(m.get("meta"), dict)
            else None
        )
        if isinstance(mt, dict):
            kv = mt.get("kv_cache") if isinstance(mt.get("kv_cache"), dict) else {}
            last_in_toks = int(kv.get("prompt_tokens") or 0)
            last_cached_toks = int(kv.get("cached_tokens") or 0)
            break
    ctx_tel = build_context_telemetry(
        stable_prefix=prefix,
        stable_prefix_hash=prefix_hash,
        history=history,
        loaded_skills=accum_skills,
        model=str(session.get("model_name") or ""),
        provider=str(session.get("model_provider") or ""),
        input_tokens=last_in_toks,
        cached_tokens=last_cached_toks,
    )
    pending_ckpts = (
        store.list_pending_session_checkpoints(
            session_id,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if hasattr(store, "list_pending_session_checkpoints")
        else []
    )
    return {
        "session": session,
        "messages": messages,
        "context_telemetry": ctx_tel,
        "pending_checkpoints": pending_ckpts,
    }


@router.post("/chat/sessions/{session_id}/fork")
def fork_chat_session_endpoint(
    session_id: str,
    req: ChatSessionForkRequest,
    request: Request,
) -> dict[str, Any]:
    """从已有会话分叉创建新会话进行假设排障（克隆消息前缀与事件账本，严格按 tenant_id + owner_user_id 隔离）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    if not hasattr(store, "fork_chat_session"):
        raise HTTPException(status_code=501, detail="当前存储后端不支持会话分叉。")
    try:
        return store.fork_chat_session(
            session_id,
            new_title=req.title,
            up_to_message_id=req.up_to_message_id,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/chat/sessions/{session_id}/events")
def list_chat_session_events_endpoint(
    session_id: str,
    request: Request,
    limit: int = 200,
) -> dict[str, Any]:
    """查询当前会话的追加式事件账本（turn/start、tool/call、assistant/attempt、approval/* 等，严格归属隔离）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    store = _api.get_trace_store()
    sess = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(
            status_code=404, detail=f"Session '{session_id}' not found or forbidden."
        )
    safe_limit = max(1, min(500, int(limit)))
    events = (
        store.list_session_events(
            session_id,
            limit=safe_limit,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if hasattr(store, "list_session_events")
        else []
    )
    return {"session_id": session_id, "count": len(events), "events": events}


@router.get("/chat/sessions/{session_id}/export")
def export_chat_session_report(session_id: str, request: Request) -> Response:
    """将当前会话导出为标准 Markdown 排障复盘报告（含工具轨迹、引用与 HITL 审批审计摘要）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    store = _api.get_trace_store()
    sess = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(
            status_code=404, detail=f"Session '{session_id}' not found or forbidden."
        )
    messages = store.list_chat_messages(
        session_id,
        limit=200,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    events = (
        store.list_session_events(
            session_id,
            limit=200,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if hasattr(store, "list_session_events")
        else []
    )
    title = str(sess.get("title") or "排障复盘报告").strip()
    lines = [
        f"# {title}",
        "",
        "## 会话元数据",
        f"- **Session ID**: `{session_id}`",
        f"- **租户 / 工程师**: `{principal.tenant_id}` / `{principal.username}` (`{principal.role}`)",
        f"- **模型**: `{sess.get('model_provider') or 'local'}:{sess.get('model_name') or ''}`",
        f"- **启用插件**: `{', '.join(sess.get('enabled_plugins') or []) or '无'}`",
        f"- **更新时间**: `{sess.get('updated_at') or ''}`",
        "",
        "## 对话与排障记录",
        "",
    ]
    for msg in messages:
        role_label = {"user": "工程师提问", "assistant": "BoardOps 分析结论"}.get(
            str(msg.get("role") or ""), str(msg.get("role") or "system")
        )
        lines.append(f"### {role_label} ({msg.get('created_at') or ''})")
        lines.append("")
        lines.append(str(msg.get("content") or "").strip())
        meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
        steps = meta.get("steps") if isinstance(meta.get("steps"), list) else []
        if steps:
            lines.append("")
            lines.append("**工具执行记录：**")
            for st in steps:
                if isinstance(st, dict):
                    tname = st.get("tool_name") or st.get("plugin") or "tool"
                    status = st.get("status") or "ok"
                    summary = str(st.get("summary") or st.get("output_preview") or "")[:180]
                    lines.append(f"- `{tname}` [{status}] {summary}")
        lines.append("")

    approval_events = [
        ev for ev in events if "approval" in str(ev.get("event_type") or "").lower()
    ]
    if approval_events:
        lines.append("## 高危操作 HITL 审批审计摘要")
        lines.append("")
        for ev in approval_events:
            lines.append(
                f"- `{ev.get('created_at') or ''}` `{ev.get('event_type')}`: `{ev.get('payload')}`"
            )
        lines.append("")

    md_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id)[:48] or "session"
    return Response(
        content=md_bytes,
        media_type="text/markdown; charset=utf-8",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="boardops_report_{safe_base}.md"',
        },
    )


# ==================== v7.0 Phase 2 BYOD 离线日志包自助上传与确定性巡检 ====================


def _resolve_user_log_bundle_root(principal: Principal, bundle_id: str) -> Path:
    cfg = _api.get_settings()
    base = (
        Path(tempfile.gettempdir()) / "boardops_workspaces"
        if cfg.demo_mode
        else cfg.workspace_sandbox_dir
    )
    return resolve_jailed_workspace_root(
        base,
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        session_id=f"logbundle_{bundle_id}",
        create=True,
    )


@router.get("/workspace/logs")
def list_uploaded_log_bundles(request: Request) -> dict[str, Any]:
    """列出当前用户已上传的 BYOD 离线日志包（严格按租户+用户归属隔离）。"""
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权管理离线日志巡检包。")
    _api._require_scope(principal, "tools:read")
    bundles = _api.get_trace_store().list_user_log_bundles(
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    return {"bundles": bundles}


@router.post("/workspace/logs/upload")
async def upload_and_inspect_log_bundle(
    request: Request,
    file: Annotated[UploadFile, File()],
    name: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    """自助上传单日志文件或 .zip/.tar.gz 日志压缩包并立即执行确定性降噪巡检与注入检测。"""
    principal = await anyio.to_thread.run_sync(_api._resolve_principal, request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权上传离线日志包。")
    _api._require_scope(principal, "tools:read")
    await anyio.to_thread.run_sync(_api._enforce_demo_rate_limit, request)

    raw_bytes = await _api._read_upload_bounded(file)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传日志文件为空。")
    orig_name = Path(file.filename or "uploaded.log").name
    bundle_id = f"log_{uuid.uuid4().hex[:10]}"
    display_name = name.strip() or Path(orig_name).stem or bundle_id

    def _extract_and_inspect() -> dict[str, Any]:
        dest_dir = _resolve_user_log_bundle_root(principal, bundle_id)
        try:
            extracted_files, total_bytes = safe_extract_log_upload(orig_name, raw_bytes, dest_dir)
            report = inspect_log_bundle(bundle_id=bundle_id, bundle_dir=dest_dir)
            if not report.get("ok"):
                raise ValueError(str(report.get("error") or "日志巡检解析失败。"))
            summary = {
                "stats": report.get("stats") or {},
                "files_inspected": report.get("files_inspected") or extracted_files,
                "affected_modules": report.get("affected_modules") or [],
                "tainted_external_log": bool(report.get("tainted_external_log")),
            }
            bundle = _api.get_trace_store().upsert_user_log_bundle(
                bundle_id=bundle_id,
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
                name=display_name,
                source_filename=orig_name,
                file_count=len(extracted_files),
                total_bytes=total_bytes,
                storage_dir=str(dest_dir),
                last_health_status=str(report.get("health_status") or "HEALTHY"),
                last_summary=summary,
            )
            return {"bundle": bundle, "report": report}
        except Exception:
            shutil.rmtree(dest_dir, ignore_errors=True)
            raise

    try:
        return await anyio.to_thread.run_sync(_extract_and_inspect)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/workspace/logs/{bundle_id}/inspect")
def reinspect_uploaded_log_bundle(bundle_id: str, request: Request) -> dict[str, Any]:
    """重新对用户已上传的隔离日志包执行确定性四类日志巡检。"""
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权巡检离线日志包。")
    _api._require_scope(principal, "tools:read")
    _api._enforce_demo_rate_limit(request)

    store = _api.get_trace_store()
    rec = store.get_user_log_bundle(
        bundle_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
        include_storage_path=True,
    )
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Log bundle '{bundle_id}' not found.")
    storage_dir = Path(str(rec.get("storage_dir") or ""))
    if not storage_dir.is_dir():
        raise HTTPException(status_code=404, detail="日志包存储目录已不存在，请重新上传。")
    report = inspect_log_bundle(bundle_id=bundle_id, bundle_dir=storage_dir)
    if not report.get("ok"):
        raise HTTPException(status_code=400, detail=str(report.get("error") or "日志巡检失败。"))
    updated = store.upsert_user_log_bundle(
        bundle_id=bundle_id,
        tenant_id=principal.tenant_id,
        owner_user_id=str(rec["owner_user_id"]),
        name=str(rec["name"]),
        source_filename=str(rec["source_filename"]),
        file_count=int(rec["file_count"]),
        total_bytes=int(rec["total_bytes"]),
        storage_dir=str(storage_dir),
        last_health_status=str(report.get("health_status") or "HEALTHY"),
        last_summary={
            "stats": report.get("stats") or {},
            "files_inspected": report.get("files_inspected") or [],
            "affected_modules": report.get("affected_modules") or [],
            "tainted_external_log": bool(report.get("tainted_external_log")),
        },
    )
    return {"bundle": updated, "report": report}


@router.delete("/workspace/logs/{bundle_id}")
def delete_uploaded_log_bundle(bundle_id: str, request: Request) -> dict[str, Any]:
    """删除用户上传的 BYOD 离线日志包并清理磁盘目录。"""
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权删除日志包。")
    _api._require_scope(principal, "tools:read")
    _api._enforce_demo_rate_limit(request)

    store = _api.get_trace_store()
    rec = store.get_user_log_bundle(
        bundle_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
        include_storage_path=True,
    )
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Log bundle '{bundle_id}' not found.")
    deleted = store.delete_user_log_bundle(
        bundle_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Log bundle '{bundle_id}' not found.")
    sdir = str(rec.get("storage_dir") or "").strip()
    if sdir:
        p = Path(sdir)
        if p.exists() and p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
    return {"deleted": True, "bundle_id": bundle_id}


@router.patch("/chat/sessions/{session_id}")
def rename_chat_session(
    session_id: str,
    req: ChatSessionRenameRequest,
    request: Request,
) -> dict[str, Any]:
    """重命名或置顶当前用户自己的多轮对话标题（严格按 tenant_id + owner_user_id 隔离）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    sess = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(
            status_code=404, detail=f"Session '{session_id}' not found or forbidden."
        )
    clean_title: str | None = None
    if req.title is not None:
        clean_title = req.title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="会话标题不能为空。")
    if clean_title is None and req.pinned is None:
        raise HTTPException(status_code=400, detail="请至少提供 title 或 pinned 更新项。")
    if hasattr(store, "update_chat_session_meta"):
        updated = store.update_chat_session_meta(
            session_id,
            title=clean_title,
            pinned=req.pinned,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
    else:
        updated = (
            store.rename_chat_session(
                session_id,
                clean_title or sess["title"],
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
                role=principal.role,
            )
            if clean_title is not None
            else sess
        )
    if updated is None:
        raise HTTPException(
            status_code=404, detail=f"Session '{session_id}' not found or forbidden."
        )
    return updated


@router.get("/workspace/files")
def list_workspace_files(request: Request, session_id: str = "default") -> dict[str, Any]:
    """列出当前已认证主体隔离工作区内的产物文件（仅读、不建目录、防符号链接逃逸与无界遍历）。"""
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权访问隔离工作区文件。")
    _api._require_scope(principal, "tools:read")
    _api._enforce_demo_rate_limit(request)
    clean_sid = (session_id or "default").strip() or "default"
    root = _resolve_principal_workspace_dir(principal, clean_sid, create=False)
    files: list[dict[str, Any]] = []
    if root.exists() and root.is_dir() and not root.is_symlink():
        visited = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
            for fname in sorted(filenames):
                visited += 1
                if visited > 500 or len(files) >= 100:
                    break
                p = Path(dirpath) / fname
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                files.append(
                    {
                        "path": str(p.relative_to(root)).replace("\\", "/"),
                        "size_bytes": st.st_size,
                        "modified_ts": int(st.st_mtime),
                    }
                )
            if visited > 500 or len(files) >= 100:
                break
    return {"session_id": clean_sid, "files": files}


@router.get("/workspace/files/{file_path:path}")
def read_workspace_file(
    file_path: str,
    request: Request,
    session_id: str = "default",
    download: bool = False,
) -> Response:
    """安全预览或下载当前隔离工作区文件（强制 text/plain + nosniff + 有界读取，杜绝路径穿越与存储型 XSS）。"""
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权访问隔离工作区文件。")
    _api._require_scope(principal, "tools:read")
    _api._enforce_demo_rate_limit(request)
    root = _resolve_principal_workspace_dir(principal, session_id, create=False)
    if not root.exists() or root.is_symlink():
        raise HTTPException(status_code=404, detail="工作区文件不存在。")
    try:
        if _has_symlink_component(root, file_path):
            raise PermissionError("禁止通过符号链接读取工作区文件。")
        target = resolve_jailed_path(root, file_path)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="工作区文件不存在。")
    max_bytes = 1 * 1024 * 1024
    try:
        with target.open("rb") as fh:
            content = fh.read(max_bytes + 1)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="工作区文件无法读取。") from exc
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="文件超过 1 MiB 预览上限。")
    headers = {"X-Content-Type-Options": "nosniff"}
    if download:
        clean_name = re.sub(r'[\x00-\x1f\x7f"\\;]', "_", target.name).strip() or "download.txt"
        ascii_fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", clean_name).strip() or "download.txt"
        encoded_utf8 = quote(target.name.replace("\r", "").replace("\n", ""), safe="")
        headers["Content-Disposition"] = (
            f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_utf8}"
        )
    return Response(content=content, media_type="text/plain; charset=utf-8", headers=headers)


@router.delete("/chat/sessions/{session_id}")
def delete_chat_session(session_id: str, request: Request) -> dict[str, Any]:
    """删除当前用户自己的多轮对话及其历史消息与隔离工作区（跨用户删除返回 404）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    sess = _api.get_trace_store().get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    deleted = _api.get_trace_store().delete_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if not deleted:
        raise HTTPException(
            status_code=404, detail=f"Session '{session_id}' not found or forbidden."
        )
    if sess is not None:
        try:
            cfg = _api.get_settings()
            base = (
                Path(tempfile.gettempdir()) / "boardops_workspaces"
                if cfg.demo_mode
                else cfg.workspace_sandbox_dir
            )
            ws_dir = resolve_jailed_workspace_root(
                base,
                tenant_id=principal.tenant_id,
                user_id=str(sess.get("owner_user_id") or principal.user_id),
                session_id=session_id,
                create=False,
            )
            if ws_dir.exists() and ws_dir.is_dir() and not ws_dir.is_symlink():
                shutil.rmtree(ws_dir, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Workspace cleanup after session delete skipped: %s", exc)
    return {"deleted": True, "session_id": session_id}


@router.post("/chat/sessions/{session_id}/compact")
def compact_chat_session(
    session_id: str,
    request: Request,
    provider: ProviderName | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """一键压缩当前用户多轮会话历史为浓缩锚点（受 Scope、限流、配额与并发信号量保护）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    eff_provider, eff_model = _api._enforce_llm_budget(principal, model, provider=provider)
    sess = _api.get_trace_store().get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(
            status_code=404, detail=f"Session '{session_id}' not found or forbidden."
        )
    with _api._acquire_llm_slot(), _api._reserve_llm_inflight(principal, 384):
        try:
            res = _api.get_universal_loop().compact_session(
                session_id,
                provider=eff_provider,
                model=eff_model,
                tenant_id=principal.tenant_id,
                owner_user_id=str(sess.get("owner_user_id") or principal.user_id),
                role=principal.role,
            )
            _api.get_quota_manager().record_usage(
                principal,
                model=str(res.get("model") or eff_model),
                input_tokens=int(res.get("input_tokens") or 200),
                output_tokens=int(
                    res.get("output_tokens") or max(48, int(res.get("summary_chars", 0)) // 3)
                ),
                cached_tokens=int(res.get("cached_tokens") or 0),
            )
            return res
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Compact session failed (session_id=%s)", session_id)
            raise HTTPException(
                status_code=502, detail="会话上下文压缩失败，请检查上游模型状态后重试。"
            ) from exc


@router.post("/chat/runs/{run_id}/cancel")
def cancel_active_chat_run(run_id: str, request: Request) -> dict[str, Any]:
    """跨副本级联停止生成：中断正在进行的 LLM 流、并发子代理与待执行工具队列。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    try:
        cancelled = _api.get_cancel_registry().cancel(
            run_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            is_admin=can_manage_iam(principal),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"cancelled": cancelled, "run_id": run_id}


@router.post("/chat/feedback")
def submit_message_feedback(req: MessageFeedbackRequest, request: Request) -> dict[str, Any]:
    """记录对话回复的 👍/👎 质量反馈（校验会话归属，防止伪造他人会话反馈）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    sess = _api.get_trace_store().get_chat_session(
        req.session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(
            status_code=404, detail=f"Session '{req.session_id}' not found or forbidden."
        )
    return _api.get_trace_store().save_message_feedback(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        session_id=req.session_id,
        message_id=req.message_id,
        rating=req.rating,
        reason=req.reason,
        model_name=req.model_name,
        plugins=req.plugins,
    )


@router.post("/chat/sessions/{session_id}/approve")
def approve_in_chat_action(
    session_id: str,
    req: InChatApprovalRequest,
    request: Request,
) -> dict[str, Any]:
    """对话内统一 HITL 审批端点：经 UniversalAgentLoop 统一路由至 ckpt_* 或已注册的审批委托器（如 LangGraph th_*）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)
    target_id = (req.checkpoint_id or req.thread_id or "").strip()
    if not target_id:
        raise HTTPException(status_code=400, detail="Missing checkpoint_id or thread_id.")
    try:
        return _api.get_universal_loop().resume_in_chat_approval(
            target_id,
            session_id=session_id,
            principal=principal,
            approved=req.approved,
            comment=req.reason,
            idempotency_key=req.idempotency_key,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("In-chat approval failed")
        raise HTTPException(
            status_code=500, detail="对话内审批执行失败，请检查服务端日志。"
        ) from exc


@router.post("/chat/stream")
def unified_chat_stream(req: ChatStreamRequest, request: Request) -> StreamingResponse:
    """统一对话 SSE 流：经 UniversalAgentLoop 统一入口编排（支持可插拔快路径委托、FinOps 配额、SSE 归属隔离与级联 Cancel）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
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
        permitted_plugins: list[str] = []
    else:
        eff_provider, eff_model = _api._enforce_llm_budget(
            principal, req.model, provider=req.provider
        )
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        redis_layer.register_sse_owner(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id
        )
        if req.session_id:
            _api._validate_session_ownership(req.session_id, principal, allow_admin=False)
        permitted_plugins = _api._filter_permitted_plugins_with_mcp(principal, req.enabled_plugins)

    slot_lock = threading.Lock()
    slot_held = False
    if not is_replay:
        _api._acquire_llm_slot_now()
        slot_held = True

    def _release_slot() -> None:
        nonlocal slot_held
        with slot_lock:
            if slot_held:
                slot_held = False
                _api._LLM_SEMAPHORE.release()

    def _event_gen():
        est_reserve = max(256, len(req.message) // 3 + 128)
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

            stream_iter = _api.get_universal_loop().stream_chat(
                session_id=req.session_id,
                message=req.message,
                principal=principal,
                enabled_plugins=permitted_plugins,
                provider=eff_provider,
                model=eff_model,
                use_cache=req.use_cache,
                extra_payload={
                    "project_id": req.project_id,
                    "scenario_id": req.scenario_id,
                    "preset_diagram_id": req.preset_diagram_id,
                    "image_base64": req.image_base64,
                    "image_mime": req.image_mime,
                },
                run_id=run_id,
                permission_preset=req.permission_preset,
            )

            for item in stream_iter:
                ev = item["event"]
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _api._format_sse(ev, item, event_id=ev_id)
        except HTTPException as exc:
            yield _api._format_sse(
                "error", {"event": "error", "code": exc.status_code, "message": exc.detail}
            )
        except Exception:
            logger.exception("Unified chat SSE stream failed (run_id=%s)", run_id)
            yield _api._format_sse(
                "error",
                {"event": "error", "code": 500, "message": "流式对话执行异常，请稍后重试。"},
            )
        finally:
            if reserve_day is not None and reserved_toks > 0:
                _api.get_quota_manager().release_inflight(principal, reserved_toks, day=reserve_day)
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
