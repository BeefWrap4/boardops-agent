"""统一企业认证与 IAM 治理服务（双模 JWT + Scoped API Key + 预置演示账号 + 不可篡改 IAM 审计）。"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from boardops.auth.crypto import (
    decode_jwt,
    encode_jwt,
    generate_api_key,
    hash_api_key,
    hash_password,
)
from boardops.auth.models import Principal, RoleName
from boardops.auth.providers import (
    DemoImpersonateProvider,
    LocalPasswordProvider,
    OIDCIdentityProvider,
)
from boardops.auth.rbac import VALID_API_KEY_SCOPES, get_role_policy
from boardops.config import Settings, get_settings
from boardops.ops.audit_sink import get_audit_sink

DEFAULT_SEED_USERS: list[dict[str, Any]] = [
    {
        "user_id": "u_admin",
        "tenant_id": "default",
        "username": "admin",
        "display_name": "平台管理员 (Admin)",
        "password": "BoardOps#Admin2026",
        "role": "platform_admin",
        "dept": "admin",
        "security_clearance": 2,
    },
    {
        "user_id": "u_oncall",
        "tenant_id": "default",
        "username": "oncall_lead",
        "display_name": "值班专家 (Oncall Lead)",
        "password": "BoardOps#Oncall2026",
        "role": "oncall_admin",
        "dept": "oncall",
        "security_clearance": 2,
    },
    {
        "user_id": "u_rf_eng",
        "tenant_id": "default",
        "username": "rf_eng",
        "display_name": "射频研发工程师 (RF Eng)",
        "password": "BoardOps#Eng2026",
        "role": "engineer",
        "dept": "rf_hw",
        "security_clearance": 2,
    },
    {
        "user_id": "u_guest",
        "tenant_id": "default",
        "username": "guest_user",
        "display_name": "外部访客 (Guest L0)",
        "password": "BoardOps#Guest2026",
        "role": "guest",
        "dept": "guest",
        "security_clearance": 0,
    },
]


class AuthService:
    """核心认证与静态 IAM 治理服务：统一管理 JWT 签发、API Key 核验与用户/角色管理。"""

    def __init__(self, store: Any, settings: Settings | None = None, *, redis_layer: Any | None = None) -> None:
        self.store = store
        self.settings = settings or get_settings()
        self.redis = redis_layer
        self._revoked_lock = threading.Lock()
        self._revoked_jtis: dict[str, float] = {}
        self.password_provider = LocalPasswordProvider()
        self.demo_provider = DemoImpersonateProvider()
        self.oidc_provider = OIDCIdentityProvider(
            self.settings.oidc_issuer_url,
            audience=self.settings.oidc_audience,
            jwks_uri=self.settings.oidc_jwks_uri,
            role_claim=self.settings.oidc_role_claim,
            group_role_map=self.settings.oidc_group_role_map,
            default_tenant_id=self.settings.oidc_default_tenant_id,
            allowed_tenants=self.settings.oidc_allowed_tenants,
        )
        self.ensure_seed_data()

    def ensure_seed_data(self) -> None:
        """幂等初始化默认租户；仅在 demo_mode / seed_default_users / allow_dev_defaults 下初始化演示种子账号。"""
        self.store.upsert_tenant(
            tenant_id="default",
            name="Default Hardware Ops Org",
            quota_rpm=self.settings.distributed_rate_limit_per_min,
            quota_daily_tokens=self.settings.default_tenant_daily_tokens,
            allowed_models=["*"],
        )
        if not (self.settings.demo_mode or self.settings.seed_default_users or self.settings.allow_dev_defaults):
            return
        for u in DEFAULT_SEED_USERS:
            existing = self.store.get_user_by_username(u["username"])
            if existing is None:
                self.store.create_user(
                    user_id=u["user_id"],
                    tenant_id=u["tenant_id"],
                    username=u["username"],
                    display_name=u["display_name"],
                    password_hash=hash_password(u["password"]),
                    role=u["role"],
                    dept=u["dept"],
                    security_clearance=u["security_clearance"],
                )

    def issue_jwt(self, principal: Principal) -> str:
        return encode_jwt(
            {
                "sub": principal.user_id,
                "tid": principal.tenant_id,
                "usr": principal.username,
                "name": principal.display_name,
                "role": principal.role,
                "dept": principal.dept,
                "clr": principal.security_clearance,
                "am": principal.auth_method,
                "scopes": principal.scopes,
            },
            self.settings.jwt_secret,
            expire_hours=self.settings.jwt_expire_hours,
        )

    def login(self, username: str, password: str) -> tuple[Principal, str] | None:
        principal = self.password_provider.authenticate(
            {"username": username, "password": password},
            self.store,
        )
        if principal is None:
            return None
        self.store.touch_user_login(principal.user_id)
        self.store.record_iam_audit(
            actor_user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            action="login",
            target_id=principal.user_id,
            detail={"username": principal.username, "role": principal.role},
        )
        return principal, self.issue_jwt(principal)

    def demo_switch(self, username: str = "guest_user", *, record_audit: bool = True) -> tuple[Principal, str] | None:
        if self.settings.auth_mode != "demo_impersonate":
            return None
        principal = self.demo_provider.authenticate({"username": username}, self.store)
        if principal is None:
            return None
        if record_audit:
            self.store.touch_user_login(principal.user_id)
            self.store.record_iam_audit(
                actor_user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                action="demo_switch",
                target_id=principal.user_id,
                detail={"username": principal.username, "role": principal.role},
            )
        return principal, self.issue_jwt(principal)

    def revoke_jwt(self, token: str) -> bool:
        """登出或主动吊销时将 JWT jti 加入吊销列表直至令牌自然过期。"""
        claims = decode_jwt(token.strip(), self.settings.jwt_secret)
        if not claims:
            return False
        jti = str(claims.get("jti") or "").strip()
        if not jti:
            return False
        exp = int(claims.get("exp") or 0)
        ttl = max(60, exp - int(time.time()))
        if self.redis is not None and hasattr(self.redis, "revoke_jti"):
            self.redis.revoke_jti(jti, ttl_sec=ttl)
        now = time.time()
        with self._revoked_lock:
            if len(self._revoked_jtis) > 4096:
                self._revoked_jtis = {k: v for k, v in self._revoked_jtis.items() if v > now}
            self._revoked_jtis[jti] = float(exp)
        return True

    def _is_jti_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        now = time.time()
        with self._revoked_lock:
            exp = self._revoked_jtis.get(jti)
            if exp is not None:
                if exp > now:
                    return True
                self._revoked_jtis.pop(jti, None)
        if self.redis is not None and hasattr(self.redis, "is_jti_revoked"):
            return bool(self.redis.is_jti_revoked(jti))
        return False

    def oidc_exchange(self, id_token: str) -> tuple[Principal, str] | None:
        """核验企业 OIDC/SSO ID Token，自动 JIT 建档并换签本系统短生命周期会话 JWT。"""
        if not self.oidc_provider.configured:
            return None
        principal = self.oidc_provider.authenticate({"id_token": id_token}, self.store)
        if principal is None:
            return None
        self.store.touch_user_login(principal.user_id)
        detail = {"username": principal.username, "role": principal.role, "issuer": self.oidc_provider.issuer_url}
        self.store.record_iam_audit(
            actor_user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            action="oidc_login",
            target_id=principal.user_id,
            detail=detail,
        )
        get_audit_sink().emit("oidc_login", {"tenant_id": principal.tenant_id, "actor": principal.username, **detail})
        return principal, self.issue_jwt(principal)

    def authenticate_token(self, token: str) -> Principal | None:
        """统一验签 Bearer JWT 或 Scoped API Key（`bops_live_...`），始终以数据库最新激活态为准。"""
        raw = token.strip()
        if not raw:
            return None

        if raw.startswith("bops_live_"):
            key_row = self.store.get_api_key_by_hash(hash_api_key(raw))
            if not key_row or key_row.get("revoked_at"):
                return None
            exp_raw = str(key_row.get("expires_at") or "").strip()
            if exp_raw:
                try:
                    exp_dt = datetime.fromisoformat(exp_raw)
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=UTC)
                    if exp_dt <= datetime.now(UTC):
                        return None
                except ValueError:
                    return None
            user_row = self.store.get_user_by_id(key_row["user_id"])
            if not user_row or not user_row.get("is_active"):
                return None
            self.store.touch_api_key_used(key_row["key_id"])
            return Principal(
                user_id=user_row["user_id"],
                tenant_id=user_row["tenant_id"],
                username=user_row["username"],
                display_name=user_row["display_name"],
                role=user_row["role"],
                dept=user_row["dept"],
                security_clearance=int(user_row["security_clearance"]),
                auth_method="api_key",
                scopes=list(key_row.get("scopes") or ["chat", "rag", "tools:read"]),
                quota_daily_tokens=user_row.get("quota_daily_tokens"),
            )

        claims = decode_jwt(raw, self.settings.jwt_secret)
        if not claims:
            return None
        if self._is_jti_revoked(str(claims.get("jti") or "")):
            return None
        user_row = self.store.get_user_by_id(str(claims.get("sub") or ""))
        if not user_row or not user_row.get("is_active"):
            return None
        return Principal(
            user_id=user_row["user_id"],
            tenant_id=user_row["tenant_id"],
            username=user_row["username"],
            display_name=user_row["display_name"],
            role=user_row["role"],
            dept=user_row["dept"],
            security_clearance=int(user_row["security_clearance"]),
            auth_method=str(claims.get("am") or "jwt"),  # type: ignore[arg-type]
            scopes=list(claims.get("scopes") or ["*"]),
            quota_daily_tokens=user_row.get("quota_daily_tokens"),
        )

    def create_user_by_admin(
        self,
        actor: Principal,
        *,
        username: str,
        display_name: str,
        password: str,
        role: RoleName,
        dept: str,
        security_clearance: int,
        quota_daily_tokens: int | None = None,
    ) -> dict[str, Any]:
        uid = f"u_{uuid.uuid4().hex[:10]}"
        max_clr = get_role_policy(role).max_clearance
        clamped_clr = max(0, min(int(security_clearance), max_clr))
        created = self.store.create_user(
            user_id=uid,
            tenant_id=actor.tenant_id,
            username=username.strip(),
            display_name=display_name.strip() or username.strip(),
            password_hash=hash_password(password),
            role=role,
            dept=dept.strip() or "general",
            security_clearance=clamped_clr,
            quota_daily_tokens=quota_daily_tokens,
        )
        self.store.record_iam_audit(
            actor_user_id=actor.user_id,
            tenant_id=actor.tenant_id,
            action="user_create",
            target_id=uid,
            detail={"username": username, "role": role, "dept": dept, "clearance": clamped_clr},
        )
        get_audit_sink().emit(
            "role_elevated_admin" if role == "platform_admin" else "user_created",
            {
                "tenant_id": actor.tenant_id,
                "actor": actor.username,
                "target_user_id": uid,
                "username": username,
                "role": role,
            },
        )
        return created

    def update_user_by_admin(
        self,
        actor: Principal,
        user_id: str,
        *,
        role: RoleName | None = None,
        dept: str | None = None,
        security_clearance: int | None = None,
        quota_daily_tokens: int | None = None,
        is_active: bool | None = None,
    ) -> dict[str, Any] | None:
        existing = self.store.get_user_by_id(user_id)
        if existing is None or existing.get("tenant_id") != actor.tenant_id:
            return None
        effective_role: RoleName = role if role is not None else existing["role"]
        max_clr = get_role_policy(effective_role).max_clearance
        clamped_clr = security_clearance
        if clamped_clr is not None:
            clamped_clr = max(0, min(int(clamped_clr), max_clr))
        elif role is not None and int(existing["security_clearance"]) > max_clr:
            # 角色降级时自动将原有过高密级同步收紧，防止保留 L2 越权
            clamped_clr = max_clr
        updated = self.store.update_user(
            user_id=user_id,
            tenant_id=actor.tenant_id,
            role=role,
            dept=dept,
            security_clearance=clamped_clr,
            quota_daily_tokens=quota_daily_tokens,
            is_active=is_active,
        )
        if updated is not None:
            self.store.record_iam_audit(
                actor_user_id=actor.user_id,
                tenant_id=actor.tenant_id,
                action="user_update",
                target_id=user_id,
                detail={
                    "role": role,
                    "dept": dept,
                    "clearance": clamped_clr,
                    "quota_daily_tokens": quota_daily_tokens,
                    "is_active": is_active,
                },
            )
            get_audit_sink().emit(
                "role_elevated_admin" if role == "platform_admin" else "user_updated",
                {
                    "tenant_id": actor.tenant_id,
                    "actor": actor.username,
                    "target_user_id": user_id,
                    "role": role,
                    "is_active": is_active,
                },
            )
        return updated

    def create_user_api_key(
        self,
        principal: Principal,
        *,
        name: str,
        scopes: list[str] | None = None,
        expire_days: int | None = None,
    ) -> dict[str, Any]:
        plaintext, prefix, key_hash = generate_api_key()
        key_id = f"ak_{uuid.uuid4().hex[:10]}"
        requested = [str(s).strip() for s in (scopes or ["chat", "rag", "tools:read"]) if str(s).strip()]
        if not requested:
            requested = ["chat", "rag", "tools:read"]

        pol = get_role_policy(principal.role)
        allowed_for_role: set[str] = {"chat", "rag", "tools:read"}
        if pol.allow_write_tools:
            allowed_for_role.add("tools:write")
        if pol.allow_external_mcp_user or pol.allow_external_mcp_tenant:
            allowed_for_role.add("mcp:connect")
        if pol.allow_admin_observability:
            allowed_for_role.add("admin:read")
        if pol.allow_iam_manage:
            allowed_for_role.update({"iam:write", "*"})

        eff_scopes: list[str] = []
        for sc in requested:
            if sc not in VALID_API_KEY_SCOPES:
                raise ValueError(f"非法 API Key Scope：{sc}")
            if sc not in allowed_for_role:
                raise PermissionError(f"角色 '{principal.role}' 无权签发 Scope '{sc}'")
            if "*" not in principal.scopes and sc not in principal.scopes:
                raise PermissionError(f"当前令牌缺少 '{sc}' 权限，禁止越权签发更高权限 API Key")
            if sc not in eff_scopes:
                eff_scopes.append(sc)

        ttl_days = max(1, min(int(expire_days or self.settings.api_key_default_expire_days), 365))
        expires_at = (datetime.now(UTC) + timedelta(days=ttl_days)).isoformat()
        rec = self.store.create_api_key(
            key_id=key_id,
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            name=name.strip() or "default-key",
            key_prefix=prefix,
            key_hash=key_hash,
            scopes=eff_scopes,
            expires_at=expires_at,
        )
        self.store.record_iam_audit(
            actor_user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            action="apikey_create",
            target_id=key_id,
            detail={"name": name, "prefix": prefix, "scopes": eff_scopes},
        )
        get_audit_sink().emit(
            "api_key_created",
            {"tenant_id": principal.tenant_id, "actor": principal.username, "key_id": key_id, "scopes": eff_scopes},
        )
        return {**rec, "plaintext_key": plaintext}

    def revoke_api_key(self, actor: Principal, key_id: str, *, allow_tenant_wide: bool = False) -> bool:
        ok = self.store.revoke_api_key(
            key_id=key_id,
            tenant_id=actor.tenant_id,
            owner_user_id=None if allow_tenant_wide else actor.user_id,
        )
        if ok:
            self.store.record_iam_audit(
                actor_user_id=actor.user_id,
                tenant_id=actor.tenant_id,
                action="apikey_revoke",
                target_id=key_id,
                detail={"tenant_wide": allow_tenant_wide},
            )
            get_audit_sink().emit(
                "api_key_revoked",
                {"tenant_id": actor.tenant_id, "actor": actor.username, "key_id": key_id},
            )
        return ok
