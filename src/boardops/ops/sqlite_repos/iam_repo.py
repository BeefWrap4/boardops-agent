"""SQLite 单机版多租户、用户、API Key、JWT 吊销与 IAM 不可变审计子仓储。"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from typing import Any


class SqliteIamRepoMixin:
    # ==================== v4.0 IAM / 多租户 / API Key / 审计 / JWT 吊销 ====================

    def revoke_jti(self, jti: str, *, expires_at: float) -> None:
        now_ts = time.time()
        now_iso = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM revoked_jtis WHERE expires_at <= ?", (now_ts,))
            self._conn.execute(
                "INSERT OR REPLACE INTO revoked_jtis (jti, expires_at, revoked_at) VALUES (?, ?, ?)",
                (jti, float(expires_at), now_iso),
            )

    def consume_jti_once(self, jti: str, *, expires_at: float) -> bool:
        """原子一次性消费防重放键（仅首次插入成功返回 True）。"""
        now_ts = time.time()
        now_iso = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM revoked_jtis WHERE expires_at <= ?", (now_ts,))
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO revoked_jtis (jti, expires_at, revoked_at) VALUES (?, ?, ?)",
                (jti, float(expires_at), now_iso),
            )
            return cur.rowcount == 1

    def is_jti_revoked(self, jti: str) -> bool:
        now_ts = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM revoked_jtis WHERE jti = ?",
                (jti,),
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
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO tenants (tenant_id, name, quota_rpm, quota_daily_tokens, allowed_models_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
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
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tenants (tenant_id, name, quota_rpm, quota_daily_tokens, allowed_models_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id) DO UPDATE SET
                    name = excluded.name,
                    quota_rpm = excluded.quota_rpm,
                    quota_daily_tokens = excluded.quota_daily_tokens,
                    allowed_models_json = excluded.allowed_models_json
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
            self._conn.commit()
        return self.get_tenant(tenant_id) or {"tenant_id": tenant_id, "name": name}

    def get_tenant(self, tenant_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
        if not r:
            return None
        return {
            "tenant_id": r["tenant_id"],
            "name": r["name"],
            "quota_rpm": int(r["quota_rpm"]),
            "quota_daily_tokens": int(r["quota_daily_tokens"]),
            "allowed_models": json.loads(r["allowed_models_json"]),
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
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO users (
                    user_id, tenant_id, username, display_name, password_hash,
                    role, dept, security_clearance, quota_daily_tokens, is_active, created_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, '')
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
            self._conn.commit()
        u = self.get_user_by_id(user_id) or {}
        u.pop("password_hash", None)
        return u

    @staticmethod
    def _row_to_user(r: sqlite3.Row, *, include_hash: bool = True) -> dict[str, Any]:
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
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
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
        """原子初始化首个平台管理员（防并发 TOCTOU：若 users 表已有任意用户则直接返回 None）。"""
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            if row and int(row["cnt"] or 0) > 0:
                return None
            self._conn.execute(
                """
                INSERT INTO tenants (tenant_id, name, quota_rpm, quota_daily_tokens, allowed_models_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id) DO UPDATE SET name = excluded.name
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
            self._conn.execute(
                """
                INSERT INTO users (
                    user_id, tenant_id, username, display_name, password_hash,
                    role, dept, security_clearance, quota_daily_tokens, is_active, created_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, 'platform_admin', 'admin', 2, NULL, 1, ?, ?)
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
            self._conn.execute(
                """
                INSERT INTO iam_audit_logs (audit_id, actor_user_id, tenant_id, action, target_id, detail_json, created_at)
                VALUES (?, ?, ?, 'setup_initialize', ?, ?, ?)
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
        with self._lock:
            r = self._conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return self._row_to_user(r, include_hash=True) if r else None

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return self._row_to_user(r, include_hash=True) if r else None

    def list_users(self, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users WHERE tenant_id = ? ORDER BY created_at ASC",
                (tenant_id,),
            ).fetchall()
        return [self._row_to_user(r, include_hash=False) for r in rows]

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
            sets.append("role = ?")
            vals.append(role)
        if dept is not None:
            sets.append("dept = ?")
            vals.append(dept)
        if security_clearance is not None:
            sets.append("security_clearance = ?")
            vals.append(int(security_clearance))
        if quota_daily_tokens is not None:
            sets.append("quota_daily_tokens = ?")
            vals.append(int(quota_daily_tokens))
        if is_active is not None:
            sets.append("is_active = ?")
            vals.append(1 if is_active else 0)
        if password_hash is not None:
            sets.append("password_hash = ?")
            vals.append(password_hash)
        if not sets:
            u = self.get_user_by_id(user_id)
            if not u or u.get("tenant_id") != tenant_id:
                return None
            u.pop("password_hash", None)
            return u
        vals.extend([user_id, tenant_id])
        with self._lock, self._conn:
            if (role is not None and role != "platform_admin") or is_active is False:
                admin_rows = self._conn.execute(
                    "SELECT user_id FROM users WHERE tenant_id = ? AND role = 'platform_admin' AND is_active = 1",
                    (tenant_id,),
                ).fetchall()
                admin_ids = {str(r["user_id"]) for r in admin_rows}
                if user_id in admin_ids and len(admin_ids - {user_id}) == 0:
                    raise PermissionError("租户至少需保留一位启用状态的平台管理员。")
            cur = self._conn.execute(
                f"UPDATE users SET {', '.join(sets)} WHERE user_id = ? AND tenant_id = ?",
                tuple(vals),
            )
            if cur.rowcount == 0:
                return None
        u = self.get_user_by_id(user_id)
        if u:
            u.pop("password_hash", None)
        return u

    def touch_user_login(self, user_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                "UPDATE users SET last_login_at = ? WHERE user_id = ?", (now, user_id)
            )
            self._conn.commit()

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
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO api_keys (
                    key_id, user_id, tenant_id, name, key_prefix, key_hash, scopes_json,
                    expires_at, revoked_at, last_used_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', ?)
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
            self._conn.commit()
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
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM api_keys WHERE key_hash = ?", (key_hash,)
            ).fetchone()
        if not r:
            return None
        return {
            "key_id": r["key_id"],
            "user_id": r["user_id"],
            "tenant_id": r["tenant_id"],
            "name": r["name"],
            "key_prefix": r["key_prefix"],
            "scopes": json.loads(r["scopes_json"]),
            "expires_at": r["expires_at"],
            "revoked_at": r["revoked_at"],
            "last_used_at": r["last_used_at"],
            "created_at": r["created_at"],
        }

    def list_api_keys(
        self, *, tenant_id: str = "default", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if user_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM api_keys WHERE tenant_id = ? AND user_id = ? ORDER BY created_at DESC",
                    (tenant_id, user_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM api_keys WHERE tenant_id = ? ORDER BY created_at DESC",
                    (tenant_id,),
                ).fetchall()
        return [
            {
                "key_id": r["key_id"],
                "user_id": r["user_id"],
                "tenant_id": r["tenant_id"],
                "name": r["name"],
                "key_prefix": r["key_prefix"],
                "scopes": json.loads(r["scopes_json"]),
                "expires_at": r["expires_at"],
                "revoked_at": r["revoked_at"],
                "last_used_at": r["last_used_at"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def revoke_api_key(
        self,
        *,
        key_id: str,
        tenant_id: str = "default",
        owner_user_id: str | None = None,
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            if owner_user_id is not None:
                cur = self._conn.execute(
                    "UPDATE api_keys SET revoked_at = ? WHERE key_id = ? AND tenant_id = ? AND user_id = ?",
                    (now, key_id, tenant_id, owner_user_id),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE api_keys SET revoked_at = ? WHERE key_id = ? AND tenant_id = ?",
                    (now, key_id, tenant_id),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def touch_api_key_used(self, key_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE key_id = ?", (now, key_id)
            )
            self._conn.commit()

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
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO iam_audit_logs (audit_id, actor_user_id, tenant_id, action, target_id, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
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
            self._conn.commit()
        return aid

    def list_iam_audit_logs(
        self, *, tenant_id: str = "default", limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM iam_audit_logs WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                (tenant_id, limit),
            ).fetchall()
        return [
            {
                "audit_id": r["audit_id"],
                "actor_user_id": r["actor_user_id"],
                "tenant_id": r["tenant_id"],
                "action": r["action"],
                "target_id": r["target_id"],
                "detail": json.loads(r["detail_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
