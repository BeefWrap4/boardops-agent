"""企业身份提供者（IdentityProvider）抽象协议：本地密码、演示换签与真实 OIDC/JWKS 企业 SSO 验签。"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from abc import ABC, abstractmethod
from typing import Any

import httpx

from boardops.auth.crypto import hash_password, verify_password
from boardops.auth.models import Principal, RoleName

logger = logging.getLogger(__name__)

_VALID_ROLES: frozenset[str] = frozenset({"platform_admin", "oncall_admin", "engineer", "guest"})
_ASYMMETRIC_OIDC_ALGS: tuple[str, ...] = ("RS256", "RS384", "RS512", "ES256")
_ROLE_PRIORITY: dict[str, int] = {"platform_admin": 4, "oncall_admin": 3, "engineer": 2, "guest": 1}


class IdentityProvider(ABC):
    """标准企业身份源抽象接口（支持零侵入接入 Google / Okta / Keycloak / Entra ID / 飞书 OIDC）。"""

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
    """真实企业级 OIDC / SSO 身份源：支持 Discovery、JWKS 公钥缓存与热轮换、RS256/ES256 验签及 JIT 建号。"""

    provider_name = "oidc"

    def __init__(
        self,
        issuer_url: str = "",
        *,
        audience: str = "",
        jwks_uri: str = "",
        role_claim: str = "roles",
        group_role_map: dict[str, str] | str | None = None,
        jwks_ttl_sec: float = 300.0,
        timeout_sec: float = 5.0,
    ) -> None:
        self.issuer_url = issuer_url.strip().rstrip("/")
        self.audience = audience.strip()
        self._explicit_jwks_uri = jwks_uri.strip()
        self.role_claim = role_claim.strip() or "roles"
        self.jwks_ttl_sec = jwks_ttl_sec
        self.timeout_sec = timeout_sec
        self.group_role_map = self._parse_role_map(group_role_map)
        self._discovered_jwks_uri: str = ""
        self._jwks_cache: tuple[float, list[dict[str, Any]]] | None = None

    @staticmethod
    def _parse_role_map(raw: dict[str, str] | str | None) -> dict[str, str]:
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items() if str(v) in _VALID_ROLES}
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {str(k): str(v) for k, v in parsed.items() if str(v) in _VALID_ROLES}
            except json.JSONDecodeError:
                logger.warning("Invalid OIDC_GROUP_ROLE_MAP JSON ignored.")
        return {}

    @property
    def configured(self) -> bool:
        return bool(self.issuer_url)

    def _resolve_jwks_uri(self) -> str:
        if self._explicit_jwks_uri:
            return self._explicit_jwks_uri
        if self._discovered_jwks_uri:
            return self._discovered_jwks_uri
        disc_url = f"{self.issuer_url}/.well-known/openid-configuration"
        with httpx.Client(timeout=self.timeout_sec) as client:
            resp = client.get(disc_url)
            resp.raise_for_status()
            data = resp.json()
        jwks_uri = str(data.get("jwks_uri") or "").strip()
        if not jwks_uri:
            raise ValueError(f"OIDC discovery document missing jwks_uri: {disc_url}")
        self._discovered_jwks_uri = jwks_uri
        return jwks_uri

    def _fetch_jwks_keys(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh and self._jwks_cache is not None and (now - self._jwks_cache[0]) < self.jwks_ttl_sec:
            return list(self._jwks_cache[1])
        jwks_uri = self._resolve_jwks_uri()
        with httpx.Client(timeout=self.timeout_sec) as client:
            resp = client.get(jwks_uri)
            resp.raise_for_status()
            body = resp.json()
        keys = [dict(k) for k in (body.get("keys") or []) if isinstance(k, dict)]
        self._jwks_cache = (now, keys)
        return keys

    def verify_id_token(self, id_token: str) -> dict[str, Any] | None:
        """按 JWKS 公钥严格核验 OIDC ID Token（仅允许非对称 RS/ES 算法，防止 alg=none 与 HS256 混淆攻击）。"""
        if not self.configured or not id_token.strip():
            return None
        try:
            import jwt
            from jwt.algorithms import ECAlgorithm, RSAAlgorithm
        except ImportError as exc:
            logger.warning("PyJWT/cryptography not installed for OIDC verification: %s", exc)
            return None

        try:
            unverified_header = jwt.get_unverified_header(id_token)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Malformed OIDC JWT header: %s", exc)
            return None

        alg = str(unverified_header.get("alg") or "")
        if alg not in _ASYMMETRIC_OIDC_ALGS:
            logger.warning("Rejected disallowed OIDC JWT alg=%s", alg)
            return None
        kid = str(unverified_header.get("kid") or "")

        keys = self._fetch_jwks_keys(force_refresh=False)
        jwk = self._match_jwk(keys, kid=kid)
        if jwk is None:
            # 支持 IdP 密钥轮换：未命中 kid 时强制刷新一次 JWKS
            keys = self._fetch_jwks_keys(force_refresh=True)
            jwk = self._match_jwk(keys, kid=kid)
        if jwk is None:
            logger.warning("No matching JWK found for kid=%s", kid)
            return None

        try:
            kty = str(jwk.get("kty") or "").upper()
            pub_key = (
                RSAAlgorithm.from_jwk(json.dumps(jwk))
                if kty == "RSA"
                else ECAlgorithm.from_jwk(json.dumps(jwk))
            )
            options = {"verify_aud": bool(self.audience), "verify_iss": True, "verify_exp": True}
            claims = jwt.decode(
                id_token,
                key=pub_key,
                algorithms=[alg],
                issuer=self.issuer_url,
                audience=self.audience or None,
                options=options,
            )
            return dict(claims)
        except Exception as exc:  # noqa: BLE001
            logger.warning("OIDC ID Token verification failed: %s", exc)
            return None

    @staticmethod
    def _match_jwk(keys: list[dict[str, Any]], *, kid: str) -> dict[str, Any] | None:
        if kid:
            for k in keys:
                if str(k.get("kid") or "") == kid:
                    return k
            return None
        return keys[0] if len(keys) == 1 else None

    def _map_role_from_claims(self, claims: dict[str, Any]) -> RoleName:
        raw_roles = claims.get(self.role_claim)
        if raw_roles is None:
            raw_roles = claims.get("groups") or claims.get("roles") or []
        if isinstance(raw_roles, str):
            candidates = [raw_roles]
        elif isinstance(raw_roles, list):
            candidates = [str(r) for r in raw_roles]
        else:
            candidates = []

        best_role: str = "guest"
        for item in candidates:
            mapped = self.group_role_map.get(item, item)
            if mapped in _VALID_ROLES and _ROLE_PRIORITY[mapped] > _ROLE_PRIORITY[best_role]:
                best_role = mapped
        return best_role  # type: ignore[return-value]

    def authenticate(self, credential: dict[str, Any], store: Any) -> Principal | None:
        """核验 OIDC ID Token，按最小权限映射五维角色并执行 JIT 本地用户建档/同步。"""
        id_token = str(credential.get("id_token") or "").strip()
        claims = self.verify_id_token(id_token)
        if claims is None:
            return None
        sub = str(claims.get("sub") or "").strip()
        if not sub:
            return None

        email = str(claims.get("email") or "").strip()
        preferred = str(claims.get("preferred_username") or "").strip()
        username = (preferred or (email.split("@")[0] if "@" in email else "") or f"oidc_{sub[:12]}").strip()
        display_name = str(claims.get("name") or username).strip()
        tenant_id = str(claims.get("tenant_id") or claims.get("hd") or "default").strip() or "default"
        dept = str(claims.get("dept") or claims.get("department") or "sso").strip() or "sso"
        role = self._map_role_from_claims(claims)
        clearance = 2 if role in ("platform_admin", "oncall_admin", "engineer") else 0

        existing = store.get_user_by_username(username)
        if existing is None:
            uid_digest = hashlib.sha256(f"{self.issuer_url}:{sub}".encode()).hexdigest()[:12]
            user_id = f"u_oidc_{uid_digest}"
            store.upsert_tenant(tenant_id=tenant_id, name=f"OIDC Org ({tenant_id})")
            store.create_user(
                user_id=user_id,
                tenant_id=tenant_id,
                username=username,
                display_name=display_name,
                password_hash=hash_password(f"oidc-unusable-{uid_digest}"),
                role=role,
                dept=dept,
                security_clearance=clearance,
            )
            quota_override = None
        else:
            if not existing.get("is_active"):
                return None
            user_id = str(existing["user_id"])
            tenant_id = str(existing["tenant_id"])
            role = existing["role"]
            dept = str(existing["dept"])
            clearance = int(existing["security_clearance"])
            quota_override = existing.get("quota_daily_tokens")

        return Principal(
            user_id=user_id,
            tenant_id=tenant_id,
            username=username,
            display_name=display_name,
            role=role,
            dept=dept,
            security_clearance=clearance,
            auth_method="oidc_jwt",
            quota_daily_tokens=quota_override,
        )
