"""插件目录、用户持久化插件配置、外部 Streamable HTTP MCP 热接入与模型目录路由。"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from boardops.api import main as _api
from boardops.api.schemas import RuntimeMCPConnectRequest, UserPluginSettingsUpdateRequest
from boardops.auth import (
    can_connect_external_mcp,
    can_manage_iam,
    can_use_plugin,
    get_role_policy,
    has_scope,
)
from boardops.harness.plugin_settings import (
    BUILTIN_CONFIG_SCHEMAS,
    PLUGIN_CONFIG_SCHEMAS,
    normalize_plugin_configs,
)
from boardops.llm.client import list_available_models
from boardops.ops.audit_sink import get_audit_sink
from boardops.ops.net_guard import sanitize_url_for_log

logger = logging.getLogger(__name__)
router = APIRouter(tags=["plugins-mcp-models"])


@router.get("/plugins/mcp")
def list_runtime_mcp(request: Request) -> list[dict[str, Any]]:
    principal = _api._resolve_principal(request)
    pol = get_role_policy(principal.role)
    if not (pol.allow_external_mcp_user or pol.allow_external_mcp_tenant) or not (
        has_scope(principal, "tools:read") or has_scope(principal, "mcp:connect")
    ):
        return []
    return _api.get_trace_store().list_runtime_mcp_servers(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        include_all_tenant=can_manage_iam(principal),
    )


@router.post("/plugins/mcp/connect")
def connect_runtime_mcp(req: RuntimeMCPConnectRequest, request: Request) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    scope = "tenant" if req.owner_scope == "tenant" else "user"
    if not can_connect_external_mcp(principal, scope):
        raise HTTPException(
            status_code=403,
            detail=f"角色 '{principal.role}' 无权接入作用域为 '{scope}' 的外部 MCP Server。",
        )
    if req.auth_headers is not None and (
        len(req.auth_headers) > 16
        or sum(len(str(k)) + len(str(v)) for k, v in req.auth_headers.items()) > 4096
    ):
        raise HTTPException(status_code=400, detail="外部 MCP 自定义鉴权头不得超过 16 项或 4 KiB。")
    if req.default_risk_level not in ("read", "write"):
        raise HTTPException(status_code=400, detail="default_risk_level 仅支持 'read' 或 'write'。")
    try:
        return _api.get_mcp_hub().connect_runtime_server(
            name=req.name,
            url=req.url,
            owner_scope=scope,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            default_risk_level=req.default_risk_level,
            auth_headers=req.auth_headers,
            allow_private=False,
        )
    except ValueError as exc:
        get_audit_sink().emit(
            "ssrf_blocked",
            {
                "tenant_id": principal.tenant_id,
                "actor": principal.username,
                "url": sanitize_url_for_log(req.url),
                "reason": str(exc),
            },
            severity="high",
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning(
            "External MCP connect probe failed (%s): %s", sanitize_url_for_log(req.url), exc
        )
        raise HTTPException(
            status_code=502, detail="无法探测目标外部 MCP Server，请检查服务连通性与鉴权配置。"
        ) from exc


@router.delete("/plugins/mcp/{server_id}")
def delete_runtime_mcp(server_id: str, request: Request) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    if not (
        has_scope(principal, "mcp:connect")
        or has_scope(principal, "tools:write")
        or can_manage_iam(principal)
    ):
        raise HTTPException(
            status_code=403, detail="当前令牌缺少 mcp:connect 或 tools:write 作用域。"
        )
    deleted = _api.get_trace_store().delete_runtime_mcp_server(
        server_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        is_admin=can_manage_iam(principal),
    )
    if not deleted:
        raise HTTPException(
            status_code=404, detail=f"Runtime MCP server '{server_id}' not found or forbidden."
        )
    return {"deleted": True, "server_id": server_id}


@router.get("/models")
def get_selectable_models(request: Request) -> dict[str, Any]:
    """返回受鉴权且按租户 allowed_models 白名单过滤的可选模型目录，供对话台 Model Picker 使用。"""
    principal = _api._resolve_principal(request)
    catalog = list_available_models(_api.get_settings())
    qm = _api.get_quota_manager()
    filtered_models = [
        m
        for m in catalog.get("models", [])
        if qm.is_model_allowed(principal, str(m.get("id") or m.get("model") or ""))
    ]
    return {**catalog, "models": filtered_models}


@router.get("/plugins/settings")
def get_user_plugin_settings_endpoint(request: Request) -> dict[str, Any]:
    """读取当前认证用户的持久化插件默认开关、细粒度禁用工具与参数配置（带 revision 版本号）。"""
    principal = _api._resolve_principal(request)
    store = _api.get_trace_store()
    saved = store.get_user_plugin_settings(
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    return {
        **saved,
        "builtin_schemas": BUILTIN_CONFIG_SCHEMAS,
        "plugin_schemas": PLUGIN_CONFIG_SCHEMAS,
    }


@router.put("/plugins/settings")
def save_user_plugin_settings_endpoint(
    req: UserPluginSettingsUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    """保存当前认证用户的持久化插件默认开关、细粒度禁用工具与参数配置（revision 乐观锁防并发覆盖）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")

    update_default = "default_enabled_plugins" in req.model_fields_set
    filtered_enabled: list[str] | None = None
    if update_default and req.default_enabled_plugins is not None:
        filtered_enabled = _api._filter_permitted_plugins_with_mcp(
            principal, req.default_enabled_plugins
        )

    store = _api.get_trace_store()
    try:
        saved = store.save_user_plugin_settings(
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
            default_enabled_plugins=filtered_enabled,
            update_default_enabled=update_default,
            disabled_tools=req.disabled_tools if "disabled_tools" in req.model_fields_set else None,
            plugin_configs=req.plugin_configs if "plugin_configs" in req.model_fields_set else None,
            expected_revision=req.expected_revision,
        )
    except ValueError as exc:
        if str(exc).startswith("REVISION_CONFLICT"):
            raise HTTPException(
                status_code=409,
                detail="插件配置已被其他窗口修改，请刷新后重试。",
            ) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return saved


@router.get("/plugins")
def list_harness_plugins(request: Request) -> dict[str, Any]:
    """返回按当前认证主体 RBAC 标注可用性的标准插件目录、持久化用户配置、工具元数据与外部 Runtime MCP 列表。"""
    principal = _api._resolve_principal(request)
    reg = _api.get_plugin_registry()
    store = _api.get_trace_store()
    saved_settings = (
        store.get_user_plugin_settings(
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if hasattr(store, "get_user_plugin_settings")
        else {
            "default_enabled_plugins": None,
            "disabled_tools": [],
            "plugin_configs": normalize_plugin_configs(None),
            "revision": 0,
            "updated_at": "",
        }
    )
    plugin_configs = normalize_plugin_configs(saved_settings.get("plugin_configs"))
    disabled_tools = list(saved_settings.get("disabled_tools") or [])

    tool_meta_by_plugin: dict[str, list[dict[str, Any]]] = {}
    try:
        for desc in _api.get_tool_hub().list_all_descriptors():
            if desc.plugin == "builtin":
                continue
            is_write = desc.risk_level != "read"
            tool_meta_by_plugin.setdefault(desc.plugin, []).append(
                {
                    "full_name": desc.full_name,
                    "short_name": desc.short_name,
                    "description": desc.description,
                    "risk_level": desc.risk_level,
                    "requires_approval": is_write,
                    "lab_auto_review_safe": bool(getattr(desc, "lab_auto_review_safe", False)),
                    "is_concurrency_safe": desc.is_concurrency_safe,
                    "timeout_sec": desc.timeout_sec,
                    "is_write": is_write,
                }
            )
    except Exception:  # noqa: BLE001
        tool_meta_by_plugin = {}

    raw_plugins = reg.list_public_metadata()
    enriched: list[dict[str, Any]] = []
    role_permitted: list[str] = []
    for p in raw_plugins:
        pname = p["name"]
        permitted = can_use_plugin(principal, pname, p["access_mode"])
        if permitted:
            role_permitted.append(pname)
        write_set = set(p.get("write_tools") or [])
        t_list = tool_meta_by_plugin.get(pname) or [
            {
                "full_name": f"{pname}__{tn}",
                "short_name": tn,
                "description": "",
                "risk_level": "write" if tn in write_set else "read",
                "requires_approval": tn in write_set,
                "lab_auto_review_safe": tn in ("write_workspace_file", "generate_debug_cli_patch"),
                "is_concurrency_safe": tn not in write_set,
                "timeout_sec": 30.0,
                "is_write": tn in write_set,
            }
            for tn in [*(p.get("read_tools") or []), *(p.get("write_tools") or [])]
        ]
        enriched.append(
            {
                **p,
                "permitted": permitted,
                "config_schema": PLUGIN_CONFIG_SCHEMAS.get(pname, []),
                "config_values": plugin_configs.get(pname, {}),
                "tool_descriptors": t_list,
            }
        )

    saved_default = saved_settings.get("default_enabled_plugins")
    if isinstance(saved_default, list):
        default_enabled = _api._filter_permitted_plugins_with_mcp(principal, saved_default)
    else:
        default_enabled = list(role_permitted)

    builtin_configs = [
        {**sec, "values": plugin_configs.get(sec["id"], {})} for sec in BUILTIN_CONFIG_SCHEMAS
    ]

    pol = get_role_policy(principal.role)
    can_view_mcp = (pol.allow_external_mcp_user or pol.allow_external_mcp_tenant) and (
        has_scope(principal, "tools:read") or has_scope(principal, "mcp:connect")
    )
    runtime_mcps = (
        store.list_runtime_mcp_servers(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
        )
        if can_view_mcp
        else []
    )
    return {
        "plugins": enriched,
        "builtin_configs": builtin_configs,
        "default_enabled": default_enabled,
        "saved_default_enabled": saved_default,
        "disabled_tools": disabled_tools,
        "plugin_configs": plugin_configs,
        "settings_revision": int(saved_settings.get("revision") or 0),
        "runtime_mcp_servers": runtime_mcps,
    }
