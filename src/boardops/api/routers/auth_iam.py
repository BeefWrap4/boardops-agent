"""企业级双模真鉴权（JWT / API Key / OIDC SSO）与静态 IAM 治理路由。"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from boardops.api import main as _api
from boardops.api.schemas import (
    ApiKeyCreateRequest,
    AuthLoginRequest,
    DemoSwitchRequest,
    IamUserCreateRequest,
    IamUserUpdateRequest,
    OidcExchangeRequest,
    PasswordChangeRequest,
    SetupInitializeRequest,
    TenantQuotaUpdateRequest,
)
from boardops.auth import ROLE_POLICIES, Principal, can_manage_iam, get_role_policy
from boardops.auth.crypto import hash_password, verify_password
from boardops.llm.provider_registry import PROVIDER_PRESETS, ModelProviderRegistry
from boardops.ops.audit_sink import get_audit_sink
from boardops.ops.quota import QuotaExceededError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth-iam"])
_SETUP_USERNAME_RE = re.compile(r"^[A-Za-z0-9._@-]{3,64}$")


def _auth_payload(principal: Principal, token: str | None = None) -> dict[str, Any]:
    settings = _api.get_settings()
    pol = get_role_policy(principal.role)
    quota_snap = (
        _api.get_quota_manager().get_principal_quota_snapshot(principal)
        if principal.role != "guest"
        else {
            "tenant_limit": settings.default_tenant_daily_tokens,
            "user_limit": settings.default_user_daily_tokens,
        }
    )
    body: dict[str, Any] = {
        "auth_mode": settings.auth_mode,
        "oidc_configured": _api.get_auth_service().oidc_provider.configured,
        "principal": principal.model_dump(),
        "policy": pol.model_dump(),
        "quota": quota_snap,
    }
    if token:
        body["token"] = token
    if settings.auth_mode == "demo_impersonate":
        body["demo_accounts"] = [
            {
                "username": "oncall_lead",
                "label": "🛡️ 值班专家 · L2 全插件 + 高危审批",
                "role": "oncall_admin",
            },
            {
                "username": "rf_eng",
                "label": "🔧 射频研发 · L2 本部门 + 个人沙箱",
                "role": "engineer",
            },
            {"username": "guest_user", "label": "👤 外部访客 · L0 公开只读", "role": "guest"},
        ]
    return body


def _require_platform_admin(request: Request) -> Principal:
    principal = _api._resolve_principal(request)
    if not can_manage_iam(principal):
        raise HTTPException(
            status_code=403,
            detail=f"静态 IAM 治理仅限 platform_admin 角色，当前角色为 '{principal.role}'。",
        )
    return principal


def _validate_setup_password(password: str) -> None:
    if len(password) < 12:
        raise HTTPException(status_code=400, detail="初始管理员密码长度不得少于 12 位。")
    classes = sum(
        [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        ]
    )
    if classes < 2:
        raise HTTPException(
            status_code=400,
            detail="初始管理员密码需至少包含字母、数字或特殊字符中的两种组合。",
        )


@router.get("/setup/status")
def setup_status(request: Request) -> dict[str, Any]:
    """查询实例首启初始化状态（公开只读，严禁泄露用户数或任何敏感凭据）。"""
    _api._enforce_demo_rate_limit(request)
    settings = _api.get_settings()
    # 触发 AuthService 幂等初始化（若设置了 BOOTSTRAP_ADMIN_PASSWORD / DEMO_MODE 则按配置建档）
    _api.get_auth_service()
    store = _api.get_trace_store()
    needs_setup = store.count_users() == 0
    default_tenant = (settings.system_admin_tenant or "default").strip() or "default"
    has_provider = bool(
        store.list_llm_providers(tenant_id=default_tenant, enabled_only=True)
        or settings.minimax_api_key.strip()
        or settings.gemini_api_key.strip()
        or (settings.cloud_llm_base_url.strip() and settings.cloud_llm_api_key.strip())
    )
    return {
        "needs_setup": needs_setup,
        "initialized": not needs_setup,
        "auth_mode": settings.auth_mode,
        "demo_mode": settings.demo_mode,
        "has_configured_provider": has_provider,
        "default_tenant_id": default_tenant,
        "provider_presets": PROVIDER_PRESETS if needs_setup else [],
    }


@router.post("/setup/initialize")
def setup_initialize(
    req: SetupInitializeRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """零配置首启向导原子提交：仅当数据库零用户时创建首个 platform_admin（并可选挂载首个模型供应商），完成后永久返回 404。"""
    _api._enforce_login_rate_limit(request, req.username, check_account=False)
    settings = _api.get_settings()
    auth_svc = _api.get_auth_service()
    store = _api.get_trace_store()
    if store.count_users() > 0:
        raise HTTPException(
            status_code=404,
            detail="实例已完成初始化，首启引导入口已永久关闭。",
        )
    clean_username = req.username.strip()
    if not _SETUP_USERNAME_RE.fullmatch(clean_username):
        raise HTTPException(
            status_code=400,
            detail="用户名须为 3-64 位字母、数字或 . _ @ - 字符。",
        )
    _validate_setup_password(req.password)

    # 先校验可选初始模型供应商参数合法性，避免建完管理员后供应商参数报错产生半初始化体验
    tenant_id = (settings.system_admin_tenant or "default").strip() or "default"
    if req.initial_provider is not None:
        from boardops.llm.provider_registry import (
            VALID_PROVIDER_TYPES,
            _parse_allowed_private_hosts,
            validate_provider_url_syntax,
        )

        ip = req.initial_provider
        ptype = ip.provider_type.strip().lower()
        if ptype not in VALID_PROVIDER_TYPES:
            raise HTTPException(status_code=400, detail=f"不支持的模型供应商类型 '{ptype}'。")
        eff_cloud = (ptype != "local") if ip.is_cloud is None else bool(ip.is_cloud)
        if ptype == "local":
            eff_cloud = False
        ok_u, u_reason, _ = validate_provider_url_syntax(
            ip.base_url,
            provider_type=ptype,
            is_cloud=eff_cloud,
            allowed_private_hosts=_parse_allowed_private_hosts(settings),
        )
        if not ok_u:
            raise HTTPException(status_code=400, detail=u_reason)
        if not (ip.default_model.strip() or any(str(m).strip() for m in ip.models)):
            raise HTTPException(status_code=400, detail="初始模型供应商至少需填写一个默认模型 ID。")

    if not _api._LOGIN_PBKDF2_SEMAPHORE.acquire(timeout=5.0):
        raise HTTPException(
            status_code=503, detail="认证服务繁忙，请稍后重试。", headers={"Retry-After": "2"}
        )
    try:
        pw_hash = hash_password(req.password)
    finally:
        _api._LOGIN_PBKDF2_SEMAPHORE.release()

    uid = f"u_admin_{uuid.uuid4().hex[:8]}"
    created_user = store.create_initial_admin_atomic(
        user_id=uid,
        tenant_id=tenant_id,
        tenant_name=req.org_name.strip() or "BoardOps Engineering Org",
        username=clean_username,
        display_name=req.display_name.strip() or "Platform Administrator",
        password_hash=pw_hash,
        quota_rpm=settings.distributed_rate_limit_per_min,
        quota_daily_tokens=settings.default_tenant_daily_tokens,
    )
    if created_user is None:
        raise HTTPException(
            status_code=404,
            detail="实例已完成初始化，首启引导入口已永久关闭。",
        )

    created_provider: dict[str, Any] | None = None
    if req.initial_provider is not None:
        ip = req.initial_provider
        reg = ModelProviderRegistry(store, settings)
        created_provider = reg.create_provider(
            tenant_id=tenant_id,
            name=ip.name,
            provider_type=ip.provider_type,
            base_url=ip.base_url,
            api_key=ip.api_key,
            models=ip.models,
            default_model=ip.default_model,
            is_default=True,
            is_cloud=ip.is_cloud,
            enabled=True,
        )
        _api.get_llm_gateway().invalidate_dynamic_providers()

    principal = Principal(
        user_id=created_user["user_id"],
        tenant_id=created_user["tenant_id"],
        username=created_user["username"],
        display_name=created_user["display_name"],
        role="platform_admin",
        dept=created_user.get("dept") or "admin",
        security_clearance=int(created_user.get("security_clearance", 2)),
        auth_method="jwt",
        scopes=["*"],
        quota_daily_tokens=created_user.get("quota_daily_tokens"),
    )
    token = auth_svc.issue_jwt(principal)
    _api._set_auth_cookie(request, response, token)
    get_audit_sink().emit(
        "setup_initialized",
        {
            "tenant_id": tenant_id,
            "actor": principal.username,
            "org_name": req.org_name.strip(),
            "provider_configured": created_provider is not None,
        },
    )
    return {
        **_auth_payload(principal, token),
        "initialized": True,
        "provider": created_provider,
    }


@router.post("/auth/login")
def auth_login(req: AuthLoginRequest, request: Request, response: Response) -> dict[str, Any]:
    _api._enforce_login_rate_limit(request, req.username)
    if not _api._LOGIN_PBKDF2_SEMAPHORE.acquire(timeout=5.0):
        raise HTTPException(
            status_code=503, detail="认证服务繁忙，请稍后重试。", headers={"Retry-After": "2"}
        )
    try:
        res = _api.get_auth_service().login(req.username, req.password)
    finally:
        _api._LOGIN_PBKDF2_SEMAPHORE.release()
    if res is None:
        _api._record_login_failure(request, req.username)
        raise HTTPException(status_code=401, detail="用户名或密码错误，或账号已停用。")
    principal, token = res
    _api._set_auth_cookie(request, response, token)
    return _auth_payload(principal, token)


@router.post("/auth/oidc/exchange")
def auth_oidc_exchange(
    req: OidcExchangeRequest, request: Request, response: Response
) -> dict[str, Any]:
    """企业 OIDC / SSO ID Token 验签并换签会话 JWT（按客户端 IP 限流，不共享全局账号桶避免单攻击者 DoS）。"""
    _api._enforce_login_rate_limit(request, "", check_account=False)
    svc = _api.get_auth_service()
    if not svc.oidc_provider.configured:
        raise HTTPException(status_code=501, detail="OIDC_ISSUER_URL 未配置，当前未开启企业 SSO。")
    res = svc.oidc_exchange(req.id_token)
    if res is None:
        _api._record_login_failure(request, "", record_account=False)
        raise HTTPException(
            status_code=401, detail="OIDC ID Token 验签失败、已过期、重放、租户未放行或账号已禁用。"
        )
    principal, token = res
    _api._set_auth_cookie(request, response, token)
    return _auth_payload(principal, token)


@router.post("/auth/logout")
def auth_logout(request: Request, response: Response) -> dict[str, bool]:
    _api._enforce_demo_rate_limit(request)
    auth_svc = _api.get_auth_service()
    tok = _api._extract_bearer_token(request)
    if tok:
        auth_svc.revoke_jwt(tok)
    cookie_tok = (request.cookies.get("boardops_token") or "").strip()
    if cookie_tok and cookie_tok != tok:
        auth_svc.revoke_jwt(cookie_tok)
    response.delete_cookie(
        "boardops_token",
        httponly=True,
        secure=_api._is_https_request(request),
        samesite="lax",
    )
    return {"logged_out": True}


@router.post("/auth/demo-bootstrap")
@router.post("/auth/demo-switch")
def auth_demo_switch(
    req: DemoSwitchRequest, request: Request, response: Response
) -> dict[str, Any]:
    if _api.get_settings().auth_mode != "demo_impersonate":
        raise HTTPException(
            status_code=404, detail="Demo role switch is disabled when AUTH_MODE=required."
        )
    _api._enforce_login_rate_limit(request, req.username, check_account=False)
    res = _api.get_auth_service().demo_switch(req.username)
    if res is None:
        raise HTTPException(status_code=400, detail=f"无效或禁止免密切换的演示账号：{req.username}")
    principal, token = res
    _api._set_auth_cookie(request, response, token)
    return _auth_payload(principal, token)


@router.get("/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    try:
        return _auth_payload(principal)
    except QuotaExceededError:
        pol = get_role_policy(principal.role)
        return {
            "auth_mode": _api.get_settings().auth_mode,
            "principal": principal.model_dump(),
            "policy": pol.model_dump(),
            "quota_exceeded": True,
        }


@router.post("/auth/change-password")
def auth_change_password(
    req: PasswordChangeRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """用户自助修改本人登录密码（需交互会话并核验原密码，强制强口令与令牌轮换）。"""
    principal = _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许修改密码。")
    if principal.auth_method == "api_key":
        raise HTTPException(status_code=403, detail="禁止使用 API Key 修改登录密码，请使用交互会话登录。")
    if req.current_password == req.new_password:
        raise HTTPException(status_code=400, detail="新密码不能与当前密码相同。")
    _validate_setup_password(req.new_password)

    store = _api.get_trace_store()
    user_row = store.get_user_by_id(principal.user_id)
    if user_row is None or not user_row.get("is_active"):
        raise HTTPException(status_code=404, detail="当前用户不存在或已停用。")

    if not _api._LOGIN_PBKDF2_SEMAPHORE.acquire(timeout=5.0):
        raise HTTPException(
            status_code=503, detail="认证服务繁忙，请稍后重试。", headers={"Retry-After": "2"}
        )
    try:
        if not verify_password(req.current_password, str(user_row.get("password_hash") or "")):
            raise HTTPException(status_code=400, detail="当前密码不正确。")
        new_hash = hash_password(req.new_password)
    finally:
        _api._LOGIN_PBKDF2_SEMAPHORE.release()

    updated = store.update_user(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        password_hash=new_hash,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="更新密码失败，用户不存在。")

    auth_svc = _api.get_auth_service()
    old_tok = _api._extract_bearer_token(request)
    if old_tok:
        auth_svc.revoke_jwt(old_tok)
    cookie_tok = (request.cookies.get("boardops_token") or "").strip()
    if cookie_tok and cookie_tok != old_tok:
        auth_svc.revoke_jwt(cookie_tok)

    new_token = auth_svc.issue_jwt(principal)
    _api._set_auth_cookie(request, response, new_token)
    store.record_iam_audit(
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        action="password_change",
        target_id=principal.user_id,
        detail={"username": principal.username},
    )
    return {"changed": True, **_auth_payload(principal, new_token)}


@router.get("/auth/api-keys")
def list_my_api_keys(request: Request) -> list[dict[str, Any]]:
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许管理 API Key。")
    if principal.auth_method == "api_key" and not can_manage_iam(principal):
        raise HTTPException(
            status_code=403,
            detail="禁止使用非 iam:write API Key 枚举密钥列表，请使用交互会话登录。",
        )
    return _api.get_trace_store().list_api_keys(
        tenant_id=principal.tenant_id, user_id=principal.user_id
    )


@router.post("/auth/api-keys")
def create_my_api_key(req: ApiKeyCreateRequest, request: Request) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许签发 API Key。")
    if principal.auth_method == "api_key" and not can_manage_iam(principal):
        raise HTTPException(
            status_code=403,
            detail="禁止使用非 iam:write API Key 递归签发新 API Key，请使用交互会话登录。",
        )
    try:
        return _api.get_auth_service().create_user_api_key(
            principal, name=req.name, scopes=req.scopes
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/auth/api-keys/{key_id}")
def revoke_my_api_key(key_id: str, request: Request) -> dict[str, Any]:
    principal = _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    if principal.auth_method == "api_key" and not can_manage_iam(principal):
        raise HTTPException(
            status_code=403,
            detail="禁止使用普通 API Key 吊销密钥，请使用交互会话或 iam:write 权限。",
        )
    ok = _api.get_auth_service().revoke_api_key(
        principal, key_id, allow_tenant_wide=can_manage_iam(principal)
    )
    if not ok:
        raise HTTPException(status_code=404, detail=f"API Key '{key_id}' not found.")
    return {"revoked": True, "key_id": key_id}


@router.get("/iam/users")
def iam_list_users(request: Request) -> list[dict[str, Any]]:
    admin = _require_platform_admin(request)
    return _api.get_trace_store().list_users(tenant_id=admin.tenant_id)


@router.post("/iam/users")
def iam_create_user(req: IamUserCreateRequest, request: Request) -> dict[str, Any]:
    admin = _require_platform_admin(request)
    _api._enforce_demo_rate_limit(request)
    if len(req.password) < 8:
        raise HTTPException(status_code=400, detail="密码长度不得少于 8 位。")
    try:
        return _api.get_auth_service().create_user_by_admin(
            admin,
            username=req.username,
            display_name=req.display_name,
            password=req.password,
            role=req.role,
            dept=req.dept,
            security_clearance=req.security_clearance,
            quota_daily_tokens=req.quota_daily_tokens,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("IAM create user failed: %s", exc)
        raise HTTPException(
            status_code=400, detail="创建用户失败（用户名可能已存在或参数非法）。"
        ) from exc


@router.patch("/iam/users/{user_id}")
def iam_update_user(user_id: str, req: IamUserUpdateRequest, request: Request) -> dict[str, Any]:
    admin = _require_platform_admin(request)
    _api._enforce_demo_rate_limit(request)
    try:
        updated = _api.get_auth_service().update_user_by_admin(
            admin,
            user_id,
            role=req.role,
            dept=req.dept,
            security_clearance=req.security_clearance,
            quota_daily_tokens=req.quota_daily_tokens,
            is_active=req.is_active,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found.")
    return updated


@router.get("/iam/policies")
def iam_list_policies(request: Request) -> dict[str, Any]:
    _ = _api._resolve_principal(request)
    return {"policies": {k: v.model_dump() for k, v in ROLE_POLICIES.items()}}


@router.get("/iam/audit-logs")
def iam_list_audit_logs(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    admin = _require_platform_admin(request)
    return _api.get_trace_store().list_iam_audit_logs(
        tenant_id=admin.tenant_id, limit=min(max(1, limit), 200)
    )


@router.get("/iam/api-keys")
def iam_list_all_api_keys(request: Request) -> list[dict[str, Any]]:
    admin = _require_platform_admin(request)
    return _api.get_trace_store().list_api_keys(tenant_id=admin.tenant_id, user_id=None)


@router.patch("/iam/tenant/quota")
def iam_update_tenant_quota(req: TenantQuotaUpdateRequest, request: Request) -> dict[str, Any]:
    admin = _api._require_system_operator(request)
    _api._enforce_demo_rate_limit(request)
    t_row = _api.get_trace_store().get_tenant(admin.tenant_id) or {
        "name": "Default Org",
        "allowed_models": ["*"],
    }
    updated = _api.get_trace_store().upsert_tenant(
        tenant_id=admin.tenant_id,
        name=t_row["name"],
        quota_rpm=max(0, req.quota_rpm),
        quota_daily_tokens=max(0, req.quota_daily_tokens),
        allowed_models=t_row.get("allowed_models")
        if t_row.get("allowed_models") is not None
        else ["*"],
    )
    _api.get_trace_store().record_iam_audit(
        actor_user_id=admin.user_id,
        tenant_id=admin.tenant_id,
        action="tenant_quota_update",
        target_id=admin.tenant_id,
        detail={"quota_rpm": req.quota_rpm, "quota_daily_tokens": req.quota_daily_tokens},
    )
    return updated
