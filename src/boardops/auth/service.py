"""统一企业认证与 IAM 治理服务（双模 JWT + Scoped API Key + 预置演示账号 + 不可篡改 IAM 审计）。"""

from __future__ import annotations

import uuid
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
from boardops.auth.rbac import get_role_policy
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

    def __init__(self, store: Any, settings: Settings | None = None) -> None:
        self.store = store
        self.settings = settings or get_settings()
        self.password_provider = LocalPasswordProvider()
        self.demo_provider = DemoImpersonateProvider()
        self.oidc_provider = OIDCIdentityProvider(
            self.settings.oidc_issuer_url,
            audience=self.settings.oidc_audience,
            jwks_uri=self.settings.oidc_jwks_uri,
            role_claim=self.settings.oidc_role_claim,
            group_role_map=self.settings.oidc_group_role_map,
        )
        self.ensure_seed_data()

    def ensure_seed_data(self) -> None:
        """幂等初始化默认租户与 4 个标准角色演示账号（绝不覆盖已修改的用户状态）。"""
        self.store.upsert_tenant(
            tenant_id="default",
            name="Default Hardware Ops Org",
            quota_rpm=self.settings.distributed_rate_limit_per_min,
            quota_daily_tokens=self.settings.default_tenant_daily_tokens,
            allowed_models=["*"],
        )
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

    def demo_switch(self, username: str = "oncall_lead") -> tuple[Principal, str] | None:
        if self.settings.auth_mode != "demo_impersonate":
            return None
        principal = self.demo_provider.authenticate({"username": username}, self.store)
        if principal is None:
            return None
        self.store.touch_user_login(principal.user_id)
        self.store.record_iam_audit(
            actor_user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            action="demo_switch",
            target_id=principal.user_id,
            detail={"username": principal.username, "role": principal.role},
        )
        return principal, self.issue_jwt(principal)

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
        clamped_clr = security_clearance
        if role is not None and clamped_clr is not None:
            clamped_clr = max(0, min(int(clamped_clr), get_role_policy(role).max_clearance))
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
    ) -> dict[str, Any]:
        plaintext, prefix, key_hash = generate_api_key()
        key_id = f"ak_{uuid.uuid4().hex[:10]}"
        eff_scopes = scopes or ["chat", "rag", "tools:read"]
        rec = self.store.create_api_key(
            key_id=key_id,
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            name=name.strip() or "default-key",
            key_prefix=prefix,
            key_hash=key_hash,
            scopes=eff_scopes,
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
