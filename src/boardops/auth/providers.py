"""企业身份提供者（IdentityProvider）抽象协议：内置本地密码、演示换签与 OIDC 企业 SSO 扩展口。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from boardops.auth.crypto import verify_password
from boardops.auth.models import Principal


class IdentityProvider(ABC):
    """标准企业身份源抽象接口（支持零侵入接入 Okta / Entra ID / 飞书 / 钉钉 OIDC）。"""

    provider_name: str = "abstract"

    @abstractmethod
    def authenticate(self, credential: dict[str, Any], store: Any) -> Principal | None:
        """核验凭据并返回可信 Principal，失败返回 None。"""


class LocalPasswordProvider(IdentityProvider):
    """本地数据库 PBKDF2-HMAC-SHA256 账号密码认证。"""

    provider_name = "local_password"

    def authenticate(self, credential: dict[str, Any], store: Any) -> Principal | None:
        username = str(credential.get("username") or "").strip()
        password = str(credential.get("password") or "")
        if not username or not password:
            return None
        row = store.get_user_by_username(username)
        if not row or not row.get("is_active"):
            return None
        if not verify_password(password, str(row.get("password_hash") or "")):
            return None
        return Principal(
            user_id=row["user_id"],
            tenant_id=row["tenant_id"],
            username=row["username"],
            display_name=row["display_name"],
            role=row["role"],
            dept=row["dept"],
            security_clearance=int(row["security_clearance"]),
            auth_method="jwt",
            quota_daily_tokens=row.get("quota_daily_tokens"),
        )


class DemoImpersonateProvider(IdentityProvider):
    """演示模式角色换签提供者：仅允许切换到预置演示账号，并由服务端签发真实 JWT。"""

    provider_name = "demo_impersonate"
    ALLOWED_DEMO_USERNAMES = frozenset({"admin", "oncall_lead", "rf_eng", "guest_user"})

    def authenticate(self, credential: dict[str, Any], store: Any) -> Principal | None:
        username = str(credential.get("username") or "oncall_lead").strip()
        if username not in self.ALLOWED_DEMO_USERNAMES:
            return None
        row = store.get_user_by_username(username)
        if not row or not row.get("is_active"):
            return None
        return Principal(
            user_id=row["user_id"],
            tenant_id=row["tenant_id"],
            username=row["username"],
            display_name=row["display_name"],
            role=row["role"],
            dept=row["dept"],
            security_clearance=int(row["security_clearance"]),
            auth_method="demo_jwt",
            quota_daily_tokens=row.get("quota_daily_tokens"),
        )


class OIDCIdentityProvider(IdentityProvider):
    """企业级 OIDC / SSO 扩展契约（预留对接 Okta / Azure AD / 飞书 / 钉钉）。"""

    provider_name = "oidc"

    def __init__(self, issuer_url: str = "") -> None:
        self.issuer_url = issuer_url.strip().rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.issuer_url)

    def authenticate(self, credential: dict[str, Any], store: Any) -> Principal | None:
        _ = (credential, store)
        if not self.configured:
            return None
        raise NotImplementedError(
            "OIDCIdentityProvider is an enterprise extension point; configure JWKS verification for your IdP."
        )
