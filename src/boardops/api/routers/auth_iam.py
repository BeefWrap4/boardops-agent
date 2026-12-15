"""企业级双模真鉴权（JWT / API Key / OIDC SSO）与静态 IAM 治理路由。"""

from __future__ import annotations

import logging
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
    TenantQuotaUpdateRequest,
)
from boardops.auth import ROLE_POLICIES, Principal, can_manage_iam, get_role_policy
from boardops.ops.quota import QuotaExceededError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth-iam"])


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
