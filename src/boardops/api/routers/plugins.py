"""插件目录、用户持久化插件配置、外部 Streamable HTTP MCP 热接入与模型目录路由。"""

from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, File, HTTPException, Request, UploadFile

from boardops.api import main as _api
from boardops.api.schemas import (
    ModelProviderCreateRequest,
    ModelProviderUpdateRequest,
    ProjectCreateRequest,
    ProjectTicketCreateRequest,
    ProjectTicketUpdateRequest,
    ProjectUpdateRequest,
    RuntimeMCPConnectRequest,
    SouthboundConnectionCreateRequest,
    UserPluginSettingsUpdateRequest,
)
from boardops.auth import (
    can_connect_external_mcp,
    can_manage_iam,
    can_use_plugin,
    get_role_policy,
    has_scope,
)
from boardops.drivers.base import DEFAULT_HTTP_READONLY_PATHS, DEFAULT_SSH_READONLY_WHITELIST
from boardops.drivers.registry import SouthboundDriverRegistry
from boardops.harness.plugin_settings import (
    BUILTIN_CONFIG_SCHEMAS,
    PLUGIN_CONFIG_SCHEMAS,
    normalize_plugin_configs,
)
from boardops.llm.client import list_available_models
from boardops.llm.provider_registry import PROVIDER_PRESETS, ModelProviderRegistry
from boardops.ops.audit_sink import get_audit_sink
from boardops.ops.net_guard import sanitize_url_for_log
from boardops.rag.kb_service import slugify_collection
from boardops.tools.register_loader import parse_register_spec_upload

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
    """返回受鉴权且按租户 allowed_models 白名单过滤的可选模型目录（优先呈现租户动态模型供应商）。"""
    principal = _api._resolve_principal(request)
    catalog = list_available_models(
        _api.get_settings(),
        store=_api.get_trace_store(),
        tenant_id=principal.tenant_id,
    )
    qm = _api.get_quota_manager()
    filtered_models = [
        m
        for m in catalog.get("models", [])
        if qm.is_model_allowed(principal, str(m.get("id") or m.get("model") or ""))
    ]
    return {**catalog, "models": filtered_models}


def _require_provider_admin(request: Request):
    principal = _api._resolve_principal(request)
    if not can_manage_iam(principal):
        raise HTTPException(
            status_code=403,
            detail=f"模型供应商热配置仅限 platform_admin 角色，当前角色为 '{principal.role}'。",
        )
    return principal


@router.get("/settings/providers")
def list_model_providers(request: Request) -> dict[str, Any]:
    """列出当前租户已配置的动态模型供应商（不回传加密密文或明文 API Key）与常用供应商预设。"""
    principal = _api._require_admin(request)
    store = _api.get_trace_store()
    settings = _api.get_settings()
    reg = ModelProviderRegistry(store, settings)
    providers = reg.list_providers(tenant_id=principal.tenant_id)
    eff_provider, eff_model = _api._resolve_effective_provider_model(
        None, None, tenant_id=principal.tenant_id
    )
    return {
        "providers": providers,
        "presets": PROVIDER_PRESETS,
        "effective_default_provider": eff_provider,
        "effective_default_model": eff_model,
        "can_manage": can_manage_iam(principal),
    }


@router.post("/settings/providers")
def create_model_provider(
    req: ModelProviderCreateRequest,
    request: Request,
) -> dict[str, Any]:
    """新增租户动态模型供应商（AES-256-GCM 信封加密存储 API Key 并立即热重载 LLMGateway）。"""
    admin = _require_provider_admin(request)
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    reg = ModelProviderRegistry(store, _api.get_settings())
    try:
        created = reg.create_provider(
            tenant_id=admin.tenant_id,
            name=req.name,
            provider_type=req.provider_type,
            base_url=req.base_url,
            api_key=req.api_key,
            models=req.models,
            default_model=req.default_model,
            is_default=req.is_default,
            is_cloud=req.is_cloud,
            enabled=req.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _api.get_llm_gateway().invalidate_dynamic_providers()
    store.record_iam_audit(
        actor_user_id=admin.user_id,
        tenant_id=admin.tenant_id,
        action="llm_provider_create",
        target_id=str(created["provider_id"]),
        detail={
            "name": created["name"],
            "provider_type": created["provider_type"],
            "base_url": sanitize_url_for_log(str(created.get("base_url") or "")),
            "default_model": created.get("default_model"),
            "is_default": created.get("is_default"),
        },
    )
    return created


@router.patch("/settings/providers/{provider_id}")
def update_model_provider(
    provider_id: str,
    req: ModelProviderUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    """热更新动态模型供应商配置（支持仅改默认模型/启停而保留已加密 API Key），立即生效无需重启。"""
    admin = _require_provider_admin(request)
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    reg = ModelProviderRegistry(store, _api.get_settings())
    try:
        updated = reg.update_provider(
            provider_id,
            tenant_id=admin.tenant_id,
            name=req.name,
            provider_type=req.provider_type,
            base_url=req.base_url,
            api_key=req.api_key,
            clear_api_key=req.clear_api_key,
            models=req.models,
            default_model=req.default_model,
            is_default=req.is_default,
            is_cloud=req.is_cloud,
            enabled=req.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Model provider '{provider_id}' not found.")
    _api.get_llm_gateway().invalidate_dynamic_providers()
    store.record_iam_audit(
        actor_user_id=admin.user_id,
        tenant_id=admin.tenant_id,
        action="llm_provider_update",
        target_id=provider_id,
        detail={
            "name": updated["name"],
            "default_model": updated.get("default_model"),
            "is_default": updated.get("is_default"),
            "enabled": updated.get("enabled"),
        },
    )
    return updated


@router.delete("/settings/providers/{provider_id}")
def delete_model_provider(provider_id: str, request: Request) -> dict[str, Any]:
    """删除租户动态模型供应商并立即释放热连接池缓存。"""
    admin = _require_provider_admin(request)
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    reg = ModelProviderRegistry(store, _api.get_settings())
    deleted = reg.delete_provider(provider_id, tenant_id=admin.tenant_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Model provider '{provider_id}' not found.")
    _api.get_llm_gateway().invalidate_dynamic_providers()
    store.record_iam_audit(
        actor_user_id=admin.user_id,
        tenant_id=admin.tenant_id,
        action="llm_provider_delete",
        target_id=provider_id,
        detail={},
    )
    return {"deleted": True, "provider_id": provider_id}


@router.post("/settings/providers/{provider_id}/test")
def test_model_provider(provider_id: str, request: Request) -> dict[str, Any]:
    """对已保存的动态模型供应商执行真实 DNS 钉扎连通性探测与模型列表发现。"""
    admin = _require_provider_admin(request)
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    reg = ModelProviderRegistry(store, _api.get_settings())
    try:
        return reg.test_provider_connection(provider_id, tenant_id=admin.tenant_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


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


# ==================== v7.0 Phase 3 一等项目工作区、SVD/YAML 寄存器、自定义问题单与南向驱动 API ====================

_SAFE_TICKET_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,48}$")


def _validate_project_repo_path(raw_path: str) -> str:
    clean = (raw_path or "").strip()
    if not clean:
        return ""
    if "\x00" in clean or len(clean) > 512:
        raise HTTPException(status_code=400, detail="非法本地代码仓路径。")
    p = Path(clean).resolve()
    if not p.exists() or not p.is_dir():
        raise HTTPException(status_code=400, detail=f"绑定的本地代码仓目录不存在：{clean}")
    return str(p)


@router.get("/workspace/projects")
def list_workspace_projects(request: Request) -> dict[str, Any]:
    """列出当前租户的全部项目工作区（携带自定义寄存器/问题单/南向连接统计）。"""
    principal = _api._resolve_principal(request)
    projects = _api.get_trace_store().list_projects(tenant_id=principal.tenant_id)
    can_write = (
        principal.role in ("engineer", "oncall_admin", "platform_admin")
        and has_scope(principal, "tools:write")
    )
    return {
        "projects": projects,
        "can_write": can_write,
        "can_manage_connections": can_manage_iam(principal),
        "default_ssh_whitelist": list(DEFAULT_SSH_READONLY_WHITELIST),
        "default_http_paths": list(DEFAULT_HTTP_READONLY_PATHS),
    }


@router.post("/workspace/projects")
def create_workspace_project(req: ProjectCreateRequest, request: Request) -> dict[str, Any]:
    """创建新项目工作区（隔离绑定代码仓、知识库集合、寄存器字典与南向连接）。"""
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权创建项目工作区。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)

    eff_repo = _validate_project_repo_path(req.repo_path) if req.repo_path.strip() else ""
    store = _api.get_trace_store()
    raw_slug = (req.slug or "").strip() or req.name.strip()
    slug = slugify_collection(raw_slug)
    if store.get_project_by_slug(slug, tenant_id=principal.tenant_id) is not None:
        slug = f"{slug[:38]}-{uuid.uuid4().hex[:6]}"

    pid = f"proj_{uuid.uuid4().hex[:10]}"
    return store.upsert_project(
        project_id=pid,
        tenant_id=principal.tenant_id,
        slug=slug,
        name=req.name.strip(),
        description=req.description.strip(),
        repo_path=eff_repo,
        repo_git_url=req.repo_git_url.strip(),
        kb_collection_ids=[c.strip() for c in req.kb_collection_ids if c.strip()],
        default_plugins=[p.strip() for p in req.default_plugins if p.strip()],
        created_by=principal.user_id,
    )


@router.get("/workspace/projects/connections")
def list_southbound_connections(
    request: Request,
    project_id: str | None = None,
) -> dict[str, Any]:
    """列出当前租户（或指定项目）已配置的南向连接（凭据严格脱敏，永不回显密文/明文）。"""
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权查看南向设备连接。")
    conns = _api.get_trace_store().list_southbound_connections(
        tenant_id=principal.tenant_id,
        project_id=project_id,
    )
    return {"connections": conns, "can_manage": can_manage_iam(principal)}


@router.post("/workspace/projects/connections")
def create_southbound_connection(
    req: SouthboundConnectionCreateRequest,
    request: Request,
) -> dict[str, Any]:
    """新增真实南向设备/服务器连接（SSH / HTTP Webhook / 可选沙箱），凭据经 AES-GCM 信封加密落库。"""
    principal = _api._require_admin(request)
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    if (
        req.project_id.strip()
        and store.get_project(req.project_id.strip(), tenant_id=principal.tenant_id) is None
    ):
        raise HTTPException(status_code=404, detail=f"Project '{req.project_id}' not found.")
    reg_drv = SouthboundDriverRegistry(store, _api.get_settings())
    try:
        created = reg_drv.create_connection(
            tenant_id=principal.tenant_id,
            project_id=req.project_id.strip(),
            name=req.name,
            driver_type=req.driver_type,
            host=req.host,
            port=req.port,
            username=req.username,
            auth_kind=req.auth_kind,
            secret_plaintext=req.secret,
            readonly_whitelist=req.readonly_whitelist,
            max_sessions=req.max_sessions,
            timeout_sec=req.timeout_sec,
            created_by=principal.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    store.record_iam_audit(
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        action="southbound_connection_create",
        target_id=str(created["connection_id"]),
        detail={"driver_type": req.driver_type, "project_id": req.project_id.strip()},
    )
    return created


@router.delete("/workspace/projects/connections/{connection_id}")
def delete_southbound_connection(connection_id: str, request: Request) -> dict[str, Any]:
    principal = _api._require_admin(request)
    _api._enforce_demo_rate_limit(request)
    deleted = _api.get_trace_store().delete_southbound_connection(
        connection_id, tenant_id=principal.tenant_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Connection '{connection_id}' not found.")
    return {"deleted": True, "connection_id": connection_id}


@router.post("/workspace/projects/connections/{connection_id}/test")
def test_southbound_connection(connection_id: str, request: Request) -> dict[str, Any]:
    """对指定南向连接执行只读连通性健康探针（SSH uname -a / HTTP GET / 沙箱 DSP TOPO）。"""
    principal = _api._require_admin(request)
    _api._enforce_demo_rate_limit(request)
    reg_drv = SouthboundDriverRegistry(_api.get_trace_store(), _api.get_settings())
    try:
        return reg_drv.test_connection(connection_id, tenant_id=principal.tenant_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/workspace/projects/{project_id}")
def get_workspace_project(project_id: str, request: Request) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    proj = _api.get_trace_store().get_project(project_id, tenant_id=principal.tenant_id)
    if proj is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")
    return proj


@router.patch("/workspace/projects/{project_id}")
def update_workspace_project(
    project_id: str,
    req: ProjectUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权修改项目工作区配置。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    existing = store.get_project(project_id, tenant_id=principal.tenant_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")
    eff_repo = (
        _validate_project_repo_path(req.repo_path)
        if req.repo_path is not None and req.repo_path.strip()
        else ("" if req.repo_path == "" else str(existing.get("repo_path") or ""))
    )
    return store.upsert_project(
        project_id=project_id,
        tenant_id=principal.tenant_id,
        slug=str(existing["slug"]),
        name=(req.name.strip() if req.name is not None else str(existing["name"])),
        description=(
            req.description.strip()
            if req.description is not None
            else str(existing.get("description") or "")
        ),
        repo_path=eff_repo,
        repo_git_url=(
            req.repo_git_url.strip()
            if req.repo_git_url is not None
            else str(existing.get("repo_git_url") or "")
        ),
        kb_collection_ids=(
            [c.strip() for c in req.kb_collection_ids if c.strip()]
            if req.kb_collection_ids is not None
            else list(existing.get("kb_collection_ids") or [])
        ),
        default_plugins=(
            [p.strip() for p in req.default_plugins if p.strip()]
            if req.default_plugins is not None
            else list(existing.get("default_plugins") or [])
        ),
        created_by=str(existing.get("created_by") or principal.user_id),
    )


@router.delete("/workspace/projects/{project_id}")
def delete_workspace_project(project_id: str, request: Request) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权删除项目工作区。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    existing = store.get_project(project_id, tenant_id=principal.tenant_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")
    if principal.role == "engineer" and existing.get("created_by") != principal.user_id:
        raise HTTPException(status_code=403, detail="仅项目创建者或管理员可删除该项目工作区。")
    store.delete_project(project_id, tenant_id=principal.tenant_id)
    return {"deleted": True, "project_id": project_id}


@router.get("/workspace/projects/{project_id}/registers")
def list_project_registers(project_id: str, request: Request) -> dict[str, Any]:
    """列出当前项目上传的自定义 CMSIS-SVD / YAML 寄存器位域字典。"""
    principal = _api._resolve_principal(request)
    store = _api.get_trace_store()
    if store.get_project(project_id, tenant_id=principal.tenant_id) is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")
    regs = store.list_project_register_defs(tenant_id=principal.tenant_id, project_id=project_id)
    return {"project_id": project_id, "registers": regs}


@router.post("/workspace/projects/{project_id}/registers/upload")
async def upload_project_register_spec(
    project_id: str,
    request: Request,
    file: Annotated[UploadFile, File()],
) -> dict[str, Any]:
    """上传标准 ARM CMSIS-SVD (.svd/.xml) 或 YAML (.yaml/.yml) 寄存器字典并立即生效于本项目解码与 Bring-up 审校。"""
    principal = await anyio.to_thread.run_sync(_api._resolve_principal, request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权上传项目寄存器字典。")
    _api._require_scope(principal, "tools:write")
    await anyio.to_thread.run_sync(_api._enforce_demo_rate_limit, request)

    raw_bytes = await _api._read_upload_bounded(file)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传文件为空。")
    orig_name = Path(file.filename or "registers.yaml").name

    def _parse_and_store() -> dict[str, Any]:
        store = _api.get_trace_store()
        if store.get_project(project_id, tenant_id=principal.tenant_id) is None:
            raise KeyError(f"Project '{project_id}' not found.")
        parsed_defs = parse_register_spec_upload(orig_name, raw_bytes)
        saved: list[dict[str, Any]] = []
        for item in parsed_defs:
            rec = store.upsert_project_register_def(
                reg_def_id=f"reg_{uuid.uuid4().hex[:10]}",
                tenant_id=principal.tenant_id,
                project_id=project_id,
                schema_id=item["schema_id"],
                device_name=item["device_name"],
                register_name=item["register_name"],
                address=item["address"],
                bit_width=item["bit_width"],
                read_only=item["read_only"],
                source_format=item["source_format"],
                source_filename=item["source_filename"],
                datasheet_ref=item["datasheet_ref"],
                fields=item["fields"],
                created_by=principal.user_id,
            )
            saved.append(rec)
        return {"project_id": project_id, "imported_count": len(saved), "registers": saved}

    try:
        return await anyio.to_thread.run_sync(_parse_and_store)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/workspace/projects/{project_id}/registers/{reg_def_id}")
def delete_project_register_def(
    project_id: str,
    reg_def_id: str,
    request: Request,
) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权删除项目寄存器字典。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)
    deleted = _api.get_trace_store().delete_project_register_def(
        reg_def_id, tenant_id=principal.tenant_id, project_id=project_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Register def '{reg_def_id}' not found.")
    return {"deleted": True, "reg_def_id": reg_def_id}


@router.get("/workspace/projects/{project_id}/tickets")
def list_project_tickets(project_id: str, request: Request) -> dict[str, Any]:
    """列出当前项目维护的真实自定义问题单清单。"""
    principal = _api._resolve_principal(request)
    store = _api.get_trace_store()
    if store.get_project(project_id, tenant_id=principal.tenant_id) is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")
    tickets = store.list_project_tickets(tenant_id=principal.tenant_id, project_id=project_id)
    return {"project_id": project_id, "tickets": tickets}


@router.post("/workspace/projects/{project_id}/tickets")
def create_project_ticket(
    project_id: str,
    req: ProjectTicketCreateRequest,
    request: Request,
) -> dict[str, Any]:
    """在指定项目工作区内创建真实问题单（自动接入 issue_triage 工具链路）。"""
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权创建项目问题单。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    if store.get_project(project_id, tenant_id=principal.tenant_id) is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")

    raw_tid = (req.ticket_id or "").strip().upper()
    if raw_tid:
        if not _SAFE_TICKET_ID_RE.fullmatch(raw_tid):
            raise HTTPException(status_code=400, detail="问题单号仅允许字母、数字及 . _ - 字符。")
        tid = raw_tid
    else:
        tid = f"TKT-{uuid.uuid4().hex[:6].upper()}"
    return store.upsert_project_ticket(
        ticket_id=tid,
        tenant_id=principal.tenant_id,
        project_id=project_id,
        title=req.title.strip(),
        symptom=req.symptom.strip(),
        target_module=req.target_module.strip(),
        upstream_module=req.upstream_module.strip(),
        reported_version=req.reported_version.strip(),
        log_bundle_id=req.log_bundle_id.strip(),
        severity=req.severity,
        status="open",
        source=req.source.strip() or "manual",
        created_by=principal.user_id,
    )


@router.patch("/workspace/projects/{project_id}/tickets/{ticket_id}")
def update_project_ticket(
    project_id: str,
    ticket_id: str,
    req: ProjectTicketUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权更新项目问题单。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)
    store = _api.get_trace_store()
    existing = store.get_project_ticket(
        ticket_id, tenant_id=principal.tenant_id, project_id=project_id
    )
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Ticket '{ticket_id}' not found.")
    return store.upsert_project_ticket(
        ticket_id=ticket_id,
        tenant_id=principal.tenant_id,
        project_id=project_id,
        title=req.title.strip() if req.title is not None else str(existing["title"]),
        symptom=req.symptom.strip() if req.symptom is not None else str(existing["symptom"]),
        target_module=str(existing.get("target_module") or ""),
        upstream_module=str(existing.get("upstream_module") or ""),
        reported_version=str(existing.get("reported_version") or ""),
        log_bundle_id=(
            req.log_bundle_id.strip()
            if req.log_bundle_id is not None
            else str(existing.get("log_bundle_id") or "")
        ),
        severity=req.severity or str(existing.get("severity") or "medium"),
        status=req.status or str(existing.get("status") or "open"),
        source=str(existing.get("source") or "manual"),
        created_by=str(existing.get("created_by") or principal.user_id),
    )


@router.delete("/workspace/projects/{project_id}/tickets/{ticket_id}")
def delete_project_ticket(
    project_id: str,
    ticket_id: str,
    request: Request,
) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail="无权删除项目问题单。")
    _api._require_scope(principal, "tools:write")
    _api._enforce_demo_rate_limit(request)
    deleted = _api.get_trace_store().delete_project_ticket(
        ticket_id, tenant_id=principal.tenant_id, project_id=project_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Ticket '{ticket_id}' not found.")
    return {"deleted": True, "ticket_id": ticket_id}
