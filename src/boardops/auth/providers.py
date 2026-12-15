"""企业身份提供者（IdentityProvider）抽象协议：本地密码、演示换签与真实 OIDC/JWKS 企业 SSO 验签。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import urlparse

from boardops.auth.crypto import hash_password, verify_password
from boardops.auth.models import Principal, RoleName
from boardops.auth.rbac import get_role_policy
from boardops.ops.net_guard import build_pinned_httpx_client, validate_and_resolve_url

logger = logging.getLogger(__name__)

_VALID_ROLES: frozenset[str] = frozenset(
    {"platform_admin", "oncall_admin", "engineer", "viewer", "guest"}
)
_ASYMMETRIC_OIDC_ALGS: tuple[str, ...] = ("RS256", "RS384", "RS512", "ES256")
_ROLE_PRIORITY: dict[str, int] = {
    "platform_admin": 5,
    "oncall_admin": 4,
    "engineer": 3,
    "viewer": 2,
    "guest": 1,
}
_SAFE_OIDC_DEPTS: frozenset[str] = frozenset(
    {"sso", "rf_hw", "baseband", "oncall", "ops", "hw_qa", "general", "guest"}
)
_TENANT_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
# OIDC 账号禁止走本地密码登录的不可匹配哨兵（非 pbkdf2_sha256$ 前缀，恒定验证失败）
_OIDC_DISABLED_PASSWORD_SENTINEL = "!oidc_password_login_disabled!"
# 预计算固定哑哈希，用于未知用户名时做恒定时间抗枚举校验
_DUMMY_PASSWORD_HASH: str = hash_password(
    "boardops-constant-time-dummy-password-2026", salt_hex="00112233445566778899aabbccddeeff"
)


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
        if not row or str(row.get("user_id") or "").startswith("u_oidc_"):
            # 恒定时间假校验：防止用户名枚举，同时彻底阻断 OIDC 外部账号通过本地密码登录
            verify_password(password, _DUMMY_PASSWORD_HASH)
            return None
        password_ok = verify_password(password, str(row.get("password_hash") or ""))
        if not row.get("is_active") or not password_ok:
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
    # 安全加固：演示换签严禁直接暴露 platform_admin（admin 必须走真实 /auth/login 密码认证）
    ALLOWED_DEMO_USERNAMES = frozenset({"oncall_lead", "rf_eng", "guest_user"})

    def authenticate(self, credential: dict[str, Any], store: Any) -> Principal | None:
        username = str(credential.get("username") or "guest_user").strip()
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
        default_tenant_id: str = "default",
        allowed_tenants: set[str] | str | None = None,
        allow_insecure_discovery: bool = False,
    ) -> None:
        self.issuer_url = issuer_url.strip().rstrip("/")
        self.audience = audience.strip()
        self._explicit_jwks_uri = jwks_uri.strip()
        self.role_claim = role_claim.strip() or "roles"
        self.jwks_ttl_sec = jwks_ttl_sec
        self.timeout_sec = timeout_sec
        self.default_tenant_id = default_tenant_id.strip() or "default"
        self.allow_insecure_discovery = allow_insecure_discovery
        if isinstance(allowed_tenants, str):
            self.allowed_tenants = {t.strip() for t in allowed_tenants.split(",") if t.strip()}
        elif isinstance(allowed_tenants, set):
            self.allowed_tenants = {str(t).strip() for t in allowed_tenants if str(t).strip()}
        else:
            self.allowed_tenants = set()
        self.group_role_map = self._parse_role_map(group_role_map)
        self._discovered_jwks_uri: str = ""
        self._jwks_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._jwks_lock = threading.Lock()
        self._last_force_refresh: float = 0.0
        self._force_refresh_cooldown_sec: float = 15.0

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
        # 必须同时配置 issuer_url 与 audience，防止跨应用 ID Token 混用攻击
        return bool(self.issuer_url and self.audience)

    def _validate_endpoint_url(self, url: str) -> tuple[str, str | None]:
        clean = url.strip()
        parsed = urlparse(clean)
        if not self.allow_insecure_discovery and parsed.scheme != "https":
            raise ValueError(f"OIDC endpoint must use https://: {url}")
        ok, reason, pinned_ip = validate_and_resolve_url(
            clean,
            allow_private=self.allow_insecure_discovery,
            require_https=not self.allow_insecure_discovery,
        )
        if not ok:
            raise ValueError(f"OIDC endpoint blocked by SSRF policy: {reason}")
        return clean, pinned_ip

    @staticmethod
    def _read_bounded_json(resp: Any, *, max_bytes: int = 256 * 1024) -> dict[str, Any]:
        buf = bytearray()
        for chunk in resp.iter_bytes(chunk_size=16384):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError(
                    f"OIDC metadata/JWKS response exceeds {max_bytes} bytes safety limit"
                )
        data = json.loads(buf.decode("utf-8"))
        if not isinstance(data, dict):
            raise TypeError("OIDC metadata/JWKS response must be a JSON object")
        return data

    def _resolve_jwks_uri(self) -> tuple[str, str | None]:
        if self._explicit_jwks_uri:
            return self._validate_endpoint_url(self._explicit_jwks_uri)
        if self._discovered_jwks_uri:
            # 每次刷新仍强制复验 DNS 并重新钉扎 IP，彻底防 DNS Rebinding
            return self._validate_endpoint_url(self._discovered_jwks_uri)
        disc_url, disc_ip = self._validate_endpoint_url(
            f"{self.issuer_url}/.well-known/openid-configuration"
        )
        with (
            build_pinned_httpx_client(
                disc_url, pinned_ip=disc_ip, timeout=self.timeout_sec, follow_redirects=False
            ) as client,
            client.stream("GET", disc_url) as resp,
        ):
            resp.raise_for_status()
            data = self._read_bounded_json(resp)
        disc_issuer = str(data.get("issuer") or "").strip().rstrip("/")
        if disc_issuer and disc_issuer != self.issuer_url:
            raise ValueError(
                f"OIDC discovery issuer mismatch: expected '{self.issuer_url}', got '{disc_issuer}'"
            )
        jwks_uri = str(data.get("jwks_uri") or "").strip()
        if not jwks_uri:
            raise ValueError(f"OIDC discovery document missing jwks_uri: {disc_url}")
        validated, jwks_ip = self._validate_endpoint_url(jwks_uri)
        self._discovered_jwks_uri = validated
        return validated, jwks_ip

    def _fetch_jwks_keys(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._jwks_lock:
            if (
                not force_refresh
                and self._jwks_cache is not None
                and (now - self._jwks_cache[0]) < self.jwks_ttl_sec
            ):
                return list(self._jwks_cache[1])
            if (now - self._last_force_refresh) < self._force_refresh_cooldown_sec and (
                force_refresh or self._jwks_cache is None
            ):
                # 冷却期防恶意随机 kid 或 IdP 故障期触发出网 JWKS 放大打满线程池
                return list(self._jwks_cache[1]) if self._jwks_cache is not None else []
            try:
                jwks_uri, jwks_ip = self._resolve_jwks_uri()
                with (
                    build_pinned_httpx_client(
                        jwks_uri,
                        pinned_ip=jwks_ip,
                        timeout=self.timeout_sec,
                        follow_redirects=False,
                    ) as client,
                    client.stream("GET", jwks_uri) as resp,
                ):
                    resp.raise_for_status()
                    body = self._read_bounded_json(resp)
                keys = [dict(k) for k in (body.get("keys") or []) if isinstance(k, dict)]
                self._jwks_cache = (now, keys)
                if force_refresh:
                    self._last_force_refresh = now
                return list(keys)
            except Exception:
                # 故障同样记入冷却期，防止持续超时阻塞 FastAPI 工作线程池
                self._last_force_refresh = time.monotonic()
                raise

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

        try:
            keys = self._fetch_jwks_keys(force_refresh=False)
            jwk = self._match_jwk(keys, kid=kid)
            if jwk is None:
                # 支持 IdP 密钥轮换：未命中 kid 时按冷却窗口安全刷新一次 JWKS
                keys = self._fetch_jwks_keys(force_refresh=True)
                jwk = self._match_jwk(keys, kid=kid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("OIDC JWKS fetch failed: %s", exc)
            return None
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
            options = {
                "verify_aud": True,
                "verify_iss": True,
                "verify_exp": True,
                "require": ["exp", "sub", "iss", "aud"],
            }
            claims = jwt.decode(
                id_token,
                key=pub_key,
                algorithms=[alg],
                issuer=self.issuer_url,
                audience=self.audience,
                options=options,
            )
            return dict(claims)
        except Exception as exc:  # noqa: BLE001
            logger.warning("OIDC ID Token verification failed: %s", exc)
            return None

    @staticmethod
    def _match_jwk(keys: list[dict[str, Any]], *, kid: str) -> dict[str, Any] | None:
        # 仅匹配用于签名的 JWK（过滤 use="enc" 加密密钥，避免同 kid 误选）
        sig_keys = [k for k in keys if str(k.get("use") or "sig").lower() == "sig"]
        if kid:
            for k in sig_keys:
                if str(k.get("kid") or "") == kid:
                    return k
            return None
        return sig_keys[0] if len(sig_keys) == 1 else None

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
            # 仅接受 group_role_map 显式白名单映射，绝不放行未映射的原始声明字符串（防自建 platform_admin 组提权）
            mapped = self.group_role_map.get(item)
            if (
                mapped
                and mapped in _VALID_ROLES
                and _ROLE_PRIORITY[mapped] > _ROLE_PRIORITY[best_role]
            ):
                best_role = mapped
        return best_role  # type: ignore[return-value]

    def authenticate(
        self,
        credential: dict[str, Any],
        store: Any,
        *,
        verified_claims: dict[str, Any] | None = None,
    ) -> Principal | None:
        """核验 OIDC ID Token，按 (issuer, sub) 严格绑定防用户名接管，并同步最小权限角色。"""
        claims = verified_claims
        if claims is None:
            id_token = str(credential.get("id_token") or "").strip()
            claims = self.verify_id_token(id_token)
        if claims is None:
            return None
        sub = str(claims.get("sub") or "").strip()
        if not sub:
            return None

        # 严格按 (issuer, sub) 派生全局唯一外部身份 ID，绝不按 preferred_username/email 合并已有本地账号（防 admin 接管）
        uid_digest = hashlib.sha256(f"{self.issuer_url}:{sub}".encode()).hexdigest()[:16]
        user_id = f"u_oidc_{uid_digest}"

        email = str(claims.get("email") or "").strip()
        preferred = str(claims.get("preferred_username") or "").strip()
        raw_username = (
            preferred or (email.split("@")[0] if "@" in email else "") or f"oidc_{sub[:12]}"
        ).strip()
        display_name = str(claims.get("name") or raw_username).strip()

        raw_tenant = str(claims.get("hd") or claims.get("tenant_id") or "").strip()
        if raw_tenant and not _TENANT_ID_RE.fullmatch(raw_tenant):
            logger.warning("Rejected OIDC login with malformed tenant claim: %r", raw_tenant[:32])
            return None
        if self.allowed_tenants:
            candidate_tenant = raw_tenant or self.default_tenant_id
            if candidate_tenant not in self.allowed_tenants:
                logger.warning("Rejected OIDC login for unapproved tenant '%s'", candidate_tenant)
                return None
            tenant_id = candidate_tenant
        else:
            # 未显式配置租户白名单时，强制收敛到 default_tenant_id，禁止外部声称任意 hd 自动建租户或混入存量租户
            tenant_id = self.default_tenant_id

        # 绝不信任外部 Token 声明 dept=admin 以免绕过 RAG 部门 ACL
        raw_dept = str(claims.get("dept") or claims.get("department") or "sso").strip().lower()
        dept = raw_dept if raw_dept in _SAFE_OIDC_DEPTS else "sso"

        role = self._map_role_from_claims(claims)
        clearance = get_role_policy(role).max_clearance

        existing = store.get_user_by_id(user_id)
        if existing is None:
            # 若目标 username 已被其他本地/外部账号占用，强制加命名空间前缀隔离
            final_username = raw_username
            if store.get_user_by_username(final_username) is not None:
                final_username = f"oidc_{uid_digest[:8]}_{raw_username}"[:60]
            # 仅在租户不存在时初始化，严禁使用 upsert_tenant 覆写已有租户的配额与模型白名单
            if hasattr(store, "ensure_tenant_exists"):
                store.ensure_tenant_exists(tenant_id=tenant_id, name=f"OIDC Org ({tenant_id})")
            elif store.get_tenant(tenant_id) is None:
                store.upsert_tenant(tenant_id=tenant_id, name=f"OIDC Org ({tenant_id})")
            try:
                store.create_user(
                    user_id=user_id,
                    tenant_id=tenant_id,
                    username=final_username,
                    display_name=display_name,
                    password_hash=_OIDC_DISABLED_PASSWORD_SENTINEL,
                    role=role,
                    dept=dept,
                    security_clearance=clearance,
                )
                username = final_username
                quota_override = None
            except Exception:  # noqa: BLE001
                concurrent = store.get_user_by_id(user_id)
                if concurrent is None:
                    # 仅 username 碰撞时再使用强唯一名前缀重试一次
                    final_username = f"oidc_{uid_digest[:8]}_{secrets.token_hex(2)}"[:60]
                    store.create_user(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        username=final_username,
                        display_name=display_name,
                        password_hash=_OIDC_DISABLED_PASSWORD_SENTINEL,
                        role=role,
                        dept=dept,
                        security_clearance=clearance,
                    )
                    username = final_username
                    quota_override = None
                else:
                    if not concurrent.get("is_active"):
                        return None
                    username = str(concurrent["username"])
                    tenant_id = str(concurrent["tenant_id"])
                    dept = str(concurrent["dept"])
                    quota_override = concurrent.get("quota_daily_tokens")
        else:
            if not existing.get("is_active"):
                return None
            existing_tenant = str(existing["tenant_id"])
            if self.allowed_tenants and existing_tenant not in self.allowed_tenants:
                logger.warning(
                    "Rejected returning OIDC user whose tenant '%s' is no longer allowlisted",
                    existing_tenant,
                )
                return None
            username = str(existing["username"])
            tenant_id = existing_tenant
            dept = str(existing["dept"])
            quota_override = existing.get("quota_daily_tokens")
            # 每次 SSO 登录同步 IdP 最新角色与密级，确保 IdP 撤销权限即时生效
            if existing["role"] != role or int(existing["security_clearance"]) != clearance:
                store.update_user(
                    user_id=user_id,
                    tenant_id=tenant_id,
                    role=role,
                    security_clearance=clearance,
                )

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
