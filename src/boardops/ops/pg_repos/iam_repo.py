"""PostgreSQL 16 多租户、用户、API Key、JWT 吊销与 IAM 不可变审计子仓储。"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any


class PgIamRepoMixin:
    # ==================== v4.0 IAM / 多租户 / API Key / 审计 / JWT 吊销 ====================

    def revoke_jti(self, jti: str, *, expires_at: float) -> None:
        now_ts = time.time()
        now_iso = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM revoked_jtis WHERE expires_at <= %s", (now_ts,))
            conn.execute(
                """
                INSERT INTO revoked_jtis (jti, expires_at, revoked_at)
                VALUES (%s, %s, %s)
                ON CONFLICT(jti) DO UPDATE SET expires_at = EXCLUDED.expires_at, revoked_at = EXCLUDED.revoked_at
                """,
                (jti, float(expires_at), now_iso),
            )

    def consume_jti_once(self, jti: str, *, expires_at: float) -> bool:
        """原子一次性消费防重放键（并发安全：仅首次写入返回 True，重复或未过期冲突返回 False）。"""
        now_ts = time.time()
        now_iso = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM revoked_jtis WHERE expires_at <= %s", (now_ts,))
            row = conn.execute(
                """
                INSERT INTO revoked_jtis (jti, expires_at, revoked_at)
                VALUES (%s, %s, %s)
                ON CONFLICT(jti) DO NOTHING
                RETURNING jti
                """,
                (jti, float(expires_at), now_iso),
            ).fetchone()
            return row is not None

    def is_jti_revoked(self, jti: str) -> bool:
        now_ts = time.time()
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT expires_at FROM revoked_jtis WHERE jti = %s", (jti,)
            ).fetchone()
        return bool(row and float(row["expires_at"]) > now_ts)

    def ensure_tenant_exists(
        self,
        *,
        tenant_id: str,
        name: str,
        quota_rpm: int = 120,
        quota_daily_tokens: int = 500_000,
        allowed_models: list[str] | None = None,
    ) -> dict[str, Any]:
        """仅在租户不存在时插入默认配置（ON CONFLICT DO NOTHING），严禁覆盖已有租户配额与白名单。"""
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO tenants (tenant_id, name, quota_rpm, quota_daily_tokens, allowed_models_json, created_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT(tenant_id) DO NOTHING
                """,
                (
                    tenant_id,
                    name,
                    quota_rpm,
                    quota_daily_tokens,
                    json.dumps(
                        ["*"] if allowed_models is None else allowed_models, ensure_ascii=False
                    ),
                    now,
                ),
            )
        return self.get_tenant(tenant_id) or {"tenant_id": tenant_id, "name": name}

    def upsert_tenant(
        self,
        *,
        tenant_id: str,
        name: str,
        quota_rpm: int = 120,
        quota_daily_tokens: int = 500_000,
        allowed_models: list[str] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO tenants (tenant_id, name, quota_rpm, quota_daily_tokens, allowed_models_json, created_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT(tenant_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    quota_rpm = EXCLUDED.quota_rpm,
                    quota_daily_tokens = EXCLUDED.quota_daily_tokens,
                    allowed_models_json = EXCLUDED.allowed_models_json
                """,
                (
                    tenant_id,
                    name,
                    quota_rpm,
                    quota_daily_tokens,
                    json.dumps(
                        ["*"] if allowed_models is None else allowed_models, ensure_ascii=False
                    ),
                    now,
                ),
            )
        return self.get_tenant(tenant_id) or {"tenant_id": tenant_id, "name": name}

    def get_tenant(self, tenant_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            r = conn.execute("SELECT * FROM tenants WHERE tenant_id = %s", (tenant_id,)).fetchone()
        if not r:
            return None
        am = r["allowed_models_json"]
        return {
            "tenant_id": r["tenant_id"],
            "name": r["name"],
            "quota_rpm": int(r["quota_rpm"]),
            "quota_daily_tokens": int(r["quota_daily_tokens"]),
            "allowed_models": json.loads(am) if isinstance(am, str) else list(am),
            "created_at": r["created_at"],
        }

    def create_user(
        self,
        *,
        user_id: str,
        tenant_id: str,
        username: str,
        display_name: str,
        password_hash: str,
        role: str,
        dept: str,
        security_clearance: int,
        quota_daily_tokens: int | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, user_id, "platform_admin") as conn:
            conn.execute(
                """
                INSERT INTO users (
                    user_id, tenant_id, username, display_name, password_hash,
                    role, dept, security_clearance, quota_daily_tokens, is_active, created_at, last_login_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s, '')
                """,
                (
                    user_id,
                    tenant_id,
                    username,
                    display_name,
                    password_hash,
                    role,
                    dept,
                    int(security_clearance),
                    quota_daily_tokens,
                    now,
                ),
            )
        u = self.get_user_by_id(user_id) or {}
        u.pop("password_hash", None)
        return u

    @staticmethod
    def _decode_user_row(r: dict[str, Any], *, include_hash: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "user_id": r["user_id"],
            "tenant_id": r["tenant_id"],
            "username": r["username"],
            "display_name": r["display_name"],
            "role": r["role"],
            "dept": r["dept"],
            "security_clearance": int(r["security_clearance"]),
            "quota_daily_tokens": int(r["quota_daily_tokens"])
            if r["quota_daily_tokens"] is not None
            else None,
            "is_active": bool(r["is_active"]),
            "created_at": r["created_at"],
            "last_login_at": r["last_login_at"],
        }
        if include_hash:
            d["password_hash"] = r["password_hash"]
        return d

    def count_users(self) -> int:
        with self._system_lookup_connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        return int(row["cnt"] or 0) if row else 0

    def create_initial_admin_atomic(
        self,
        *,
        user_id: str,
        tenant_id: str,
        tenant_name: str,
        username: str,
        display_name: str,
        password_hash: str,
        quota_rpm: int = 120,
        quota_daily_tokens: int = 50_000_000,
    ) -> dict[str, Any] | None:
        """原子初始化首个平台管理员（PG 事务咨询锁彻底杜绝多副本竞态重复建档）。"""
        now = datetime.now(UTC).isoformat()
        with self._system_lookup_connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(74829105)")
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            if row and int(row["cnt"] or 0) > 0:
                return None
            conn.execute(
                """
                INSERT INTO tenants (tenant_id, name, quota_rpm, quota_daily_tokens, allowed_models_json, created_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT(tenant_id) DO UPDATE SET name = EXCLUDED.name
                """,
                (
                    tenant_id,
                    tenant_name.strip() or "BoardOps Engineering Org",
                    int(quota_rpm),
                    int(quota_daily_tokens),
                    json.dumps(["*"], ensure_ascii=False),
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO users (
                    user_id, tenant_id, username, display_name, password_hash,
                    role, dept, security_clearance, quota_daily_tokens, is_active, created_at, last_login_at
                ) VALUES (%s, %s, %s, %s, %s, 'platform_admin', 'admin', 2, NULL, TRUE, %s, %s)
                """,
                (
                    user_id,
                    tenant_id,
                    username,
                    display_name,
                    password_hash,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO iam_audit_logs (audit_id, actor_user_id, tenant_id, action, target_id, detail_json, created_at)
                VALUES (%s, %s, %s, 'setup_initialize', %s, %s::jsonb, %s)
                """,
                (
                    f"iam_{uuid.uuid4().hex[:12]}",
                    user_id,
                    tenant_id,
                    user_id,
                    json.dumps(
                        {"username": username, "tenant_name": tenant_name, "source": "setup_wizard"},
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
        u = self.get_user_by_id(user_id)
        if u:
            u.pop("password_hash", None)
        return u

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._system_lookup_connection() as conn:
            r = conn.execute("SELECT * FROM users WHERE username = %s", (username,)).fetchone()
        return self._decode_user_row(r, include_hash=True) if r else None

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self._system_lookup_connection() as conn:
            r = conn.execute("SELECT * FROM users WHERE user_id = %s", (user_id,)).fetchone()
        return self._decode_user_row(r, include_hash=True) if r else None

    def list_users(self, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            rows = conn.execute(
                "SELECT * FROM users WHERE tenant_id = %s ORDER BY created_at ASC",
                (tenant_id,),
            ).fetchall()
        return [self._decode_user_row(r, include_hash=False) for r in rows]

    def update_user(
        self,
        *,
        user_id: str,
        tenant_id: str,
        role: str | None = None,
        dept: str | None = None,
        security_clearance: int | None = None,
        quota_daily_tokens: int | None = None,
        is_active: bool | None = None,
        password_hash: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        vals: list[Any] = []
        if role is not None:
            sets.append("role = %s")
            vals.append(role)
        if dept is not None:
            sets.append("dept = %s")
            vals.append(dept)
        if security_clearance is not None:
            sets.append("security_clearance = %s")
            vals.append(int(security_clearance))
        if quota_daily_tokens is not None:
            sets.append("quota_daily_tokens = %s")
            vals.append(int(quota_daily_tokens))
        if is_active is not None:
            sets.append("is_active = %s")
            vals.append(bool(is_active))
        if password_hash is not None:
            sets.append("password_hash = %s")
            vals.append(password_hash)
        if not sets:
            u = self.get_user_by_id(user_id)
            if not u or u.get("tenant_id") != tenant_id:
                return None
            u.pop("password_hash", None)
            return u
        vals.extend([user_id, tenant_id])
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            if (role is not None and role != "platform_admin") or is_active is False:
                admin_rows = conn.execute(
                    "SELECT user_id FROM users WHERE tenant_id = %s AND role = 'platform_admin' AND is_active = TRUE FOR UPDATE",
                    (tenant_id,),
                ).fetchall()
                admin_ids = {str(r["user_id"]) for r in admin_rows}
                if user_id in admin_ids and len(admin_ids - {user_id}) == 0:
                    raise PermissionError("租户至少需保留一位启用状态的平台管理员。")
            cur = conn.execute(
                f"UPDATE users SET {', '.join(sets)} WHERE user_id = %s AND tenant_id = %s",
                tuple(vals),
            )
            if not cur.rowcount:
                return None
        u = self.get_user_by_id(user_id)
        if u:
            u.pop("password_hash", None)
        return u

    def touch_user_login(self, user_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._system_lookup_connection() as conn:
            conn.execute("UPDATE users SET last_login_at = %s WHERE user_id = %s", (now, user_id))

    def create_api_key(
        self,
        *,
        key_id: str,
        user_id: str,
        tenant_id: str,
        name: str,
        key_prefix: str,
        key_hash: str,
        scopes: list[str],
        expires_at: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, user_id, "viewer") as conn:
            conn.execute(
                """
                INSERT INTO api_keys (
                    key_id, user_id, tenant_id, name, key_prefix, key_hash, scopes_json,
                    expires_at, revoked_at, last_used_at, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, '', '', %s)
                """,
                (
                    key_id,
                    user_id,
                    tenant_id,
                    name,
                    key_prefix,
                    key_hash,
                    json.dumps(scopes, ensure_ascii=False),
                    expires_at,
                    now,
                ),
            )
        return {
            "key_id": key_id,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "name": name,
            "key_prefix": key_prefix,
            "scopes": scopes,
            "expires_at": expires_at,
            "revoked_at": "",
            "last_used_at": "",
            "created_at": now,
        }

    def get_api_key_by_hash(self, key_hash: str) -> dict[str, Any] | None:
        with self._system_lookup_connection() as conn:
            r = conn.execute("SELECT * FROM api_keys WHERE key_hash = %s", (key_hash,)).fetchone()
        if not r:
            return None
        sc = r["scopes_json"]
        return {
            "key_id": r["key_id"],
            "user_id": r["user_id"],
            "tenant_id": r["tenant_id"],
            "name": r["name"],
            "key_prefix": r["key_prefix"],
            "scopes": json.loads(sc) if isinstance(sc, str) else list(sc),
            "expires_at": r["expires_at"],
            "revoked_at": r["revoked_at"],
            "last_used_at": r["last_used_at"],
            "created_at": r["created_at"],
        }

    def list_api_keys(
        self, *, tenant_id: str = "default", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        if user_id is not None:
            with self.tenant_scoped_connection(tenant_id, user_id, "viewer") as conn:
                rows = conn.execute(
                    "SELECT * FROM api_keys WHERE tenant_id = %s AND user_id = %s ORDER BY created_at DESC",
                    (tenant_id, user_id),
                ).fetchall()
        else:
            with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
                rows = conn.execute(
                    "SELECT * FROM api_keys WHERE tenant_id = %s ORDER BY created_at DESC",
                    (tenant_id,),
                ).fetchall()
        out = []
        for r in rows:
            sc = r["scopes_json"]
            out.append(
                {
                    "key_id": r["key_id"],
                    "user_id": r["user_id"],
                    "tenant_id": r["tenant_id"],
                    "name": r["name"],
                    "key_prefix": r["key_prefix"],
                    "scopes": json.loads(sc) if isinstance(sc, str) else list(sc),
                    "expires_at": r["expires_at"],
                    "revoked_at": r["revoked_at"],
                    "last_used_at": r["last_used_at"],
                    "created_at": r["created_at"],
                }
            )
        return out

    def revoke_api_key(
        self,
        *,
        key_id: str,
        tenant_id: str = "default",
        owner_user_id: str | None = None,
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        if owner_user_id is not None:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
                cur = conn.execute(
                    "UPDATE api_keys SET revoked_at = %s WHERE key_id = %s AND tenant_id = %s AND user_id = %s",
                    (now, key_id, tenant_id, owner_user_id),
                )
                return bool(cur.rowcount and cur.rowcount > 0)
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                "UPDATE api_keys SET revoked_at = %s WHERE key_id = %s AND tenant_id = %s",
                (now, key_id, tenant_id),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def touch_api_key_used(self, key_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._system_lookup_connection() as conn:
            conn.execute("UPDATE api_keys SET last_used_at = %s WHERE key_id = %s", (now, key_id))

    def record_iam_audit(
        self,
        *,
        actor_user_id: str,
        tenant_id: str,
        action: str,
        target_id: str,
        detail: dict[str, Any] | None = None,
    ) -> str:
        aid = f"iam_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, actor_user_id, "platform_admin") as conn:
            conn.execute(
                """
                INSERT INTO iam_audit_logs (audit_id, actor_user_id, tenant_id, action, target_id, detail_json, created_at)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
                """,
                (
                    aid,
                    actor_user_id,
                    tenant_id,
                    action,
                    target_id,
                    json.dumps(detail or {}, ensure_ascii=False),
                    now,
                ),
            )
        return aid

    def list_iam_audit_logs(
        self, *, tenant_id: str = "default", limit: int = 50
    ) -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            rows = conn.execute(
                "SELECT * FROM iam_audit_logs WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                (tenant_id, limit),
            ).fetchall()
        out = []
        for r in rows:
            dt = r["detail_json"]
            out.append(
                {
                    "audit_id": r["audit_id"],
                    "actor_user_id": r["actor_user_id"],
                    "tenant_id": r["tenant_id"],
                    "action": r["action"],
                    "target_id": r["target_id"],
                    "detail": json.loads(dt) if isinstance(dt, str) else dict(dt),
                    "created_at": r["created_at"],
                }
            )
        return out
