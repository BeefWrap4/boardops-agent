"""SQLite 单机版跨会话长期记忆、工具审批检查点、外部 MCP、反馈与全局统计子仓储。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from boardops.ops.metrics_rollup import build_ops_timeseries_rollup


class SqliteHarnessRepoMixin:
    # ==================== v4.0 跨会话长期记忆、通用审批检查点、外部 MCP 与反馈 ====================

    def save_user_memory(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        content: str,
        tags: list[str] | None = None,
        source_session_id: str = "",
    ) -> dict[str, Any]:
        mid = f"mem_{uuid.uuid4().hex[:10]}"
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO user_memories (memory_id, tenant_id, owner_user_id, content, tags_json, source_session_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    tenant_id,
                    owner_user_id,
                    content.strip()[:2000],
                    json.dumps(tags or [], ensure_ascii=False),
                    source_session_id,
                    now,
                ),
            )
            self._conn.commit()
        return {
            "memory_id": mid,
            "tenant_id": tenant_id,
            "owner_user_id": owner_user_id,
            "content": content.strip()[:2000],
            "tags": tags or [],
            "source_session_id": source_session_id,
            "created_at": now,
        }

    def search_user_memories(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        query: str = "",
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM user_memories WHERE tenant_id = ? AND owner_user_id = ? ORDER BY created_at DESC LIMIT 80",
                (tenant_id, owner_user_id),
            ).fetchall()
        q_tokens = [tok for tok in query.lower().split() if tok]
        scored: list[tuple[int, dict[str, Any]]] = []
        for r in rows:
            item = {
                "memory_id": r["memory_id"],
                "content": r["content"],
                "tags": json.loads(r["tags_json"]),
                "source_session_id": r["source_session_id"],
                "created_at": r["created_at"],
            }
            if not q_tokens:
                scored.append((1, item))
                continue
            hay = (item["content"] + " " + " ".join(item["tags"])).lower()
            hits = sum(1 for tok in q_tokens if tok in hay)
            if hits > 0:
                scored.append((hits, item))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [it for _, it in scored[:limit]]

    def create_tool_checkpoint(
        self,
        *,
        checkpoint_id: str,
        session_id: str,
        tenant_id: str,
        owner_user_id: str,
        plugin: str,
        tool_name: str,
        arguments: dict[str, Any],
        risk_level: str,
        tainted: bool,
        idempotency_key: str,
        loop_messages: list[dict[str, Any]],
        pending_call_id: str,
        acl: dict[str, Any],
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tool_approval_checkpoints (
                    checkpoint_id, session_id, tenant_id, owner_user_id, status, plugin, tool_name,
                    arguments_json, risk_level, tainted, idempotency_key, loop_messages_json,
                    pending_call_id, acl_json, reviewer, decision_comment, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', NULL, ?, ?)
                """,
                (
                    checkpoint_id,
                    session_id,
                    tenant_id,
                    owner_user_id,
                    plugin,
                    tool_name,
                    json.dumps(arguments, ensure_ascii=False),
                    risk_level,
                    1 if tainted else 0,
                    idempotency_key,
                    json.dumps(loop_messages, ensure_ascii=False),
                    pending_call_id,
                    json.dumps(acl, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_tool_checkpoint(checkpoint_id) or {"checkpoint_id": checkpoint_id}

    @staticmethod
    def _row_to_checkpoint(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "checkpoint_id": r["checkpoint_id"],
            "session_id": r["session_id"],
            "tenant_id": r["tenant_id"],
            "owner_user_id": r["owner_user_id"],
            "status": r["status"],
            "plugin": r["plugin"],
            "tool_name": r["tool_name"],
            "arguments": json.loads(r["arguments_json"]),
            "risk_level": r["risk_level"],
            "tainted": bool(r["tainted"]),
            "idempotency_key": r["idempotency_key"],
            "loop_messages": json.loads(r["loop_messages_json"]),
            "pending_call_id": r["pending_call_id"],
            "acl": json.loads(r["acl_json"]),
            "reviewer": r["reviewer"],
            "decision_comment": r["decision_comment"],
            "result": json.loads(r["result_json"]) if r["result_json"] else None,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def get_tool_checkpoint(
        self,
        checkpoint_id: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM tool_approval_checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
        if not r:
            return None
        if tenant_id is not None and r["tenant_id"] != tenant_id:
            return None
        if (
            owner_user_id is not None
            and role not in {"platform_admin", "oncall_admin"}
            and r["owner_user_id"] != owner_user_id
        ):
            return None
        return self._row_to_checkpoint(r)

    def claim_tool_checkpoint(
        self,
        checkpoint_id: str,
        *,
        new_status: str = "executing",
        reviewer: str | None = None,
        decision_comment: str | None = None,
        result: dict[str, Any] | None = None,
        tenant_id: str | None = None,
        role: str = "platform_admin",
    ) -> bool:
        """原子状态认领（pending -> executing/rejected），杜绝并发双重执行。"""
        _ = role
        now = datetime.now(UTC).isoformat()
        where = "WHERE checkpoint_id = ? AND status = 'pending'"
        params: list[Any] = [
            new_status,
            reviewer,
            decision_comment,
            json.dumps(result, ensure_ascii=False) if result is not None else None,
            now,
            checkpoint_id,
        ]
        if tenant_id is not None:
            where += " AND tenant_id = ?"
            params.append(tenant_id)
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"""
                UPDATE tool_approval_checkpoints
                SET status = ?,
                    reviewer = COALESCE(?, reviewer),
                    decision_comment = COALESCE(?, decision_comment),
                    result_json = COALESCE(?, result_json),
                    updated_at = ?
                {where}
                """,
                tuple(params),
            )
            return cur.rowcount == 1

    def update_tool_checkpoint(
        self,
        checkpoint_id: str,
        *,
        status: str,
        reviewer: str | None = None,
        decision_comment: str | None = None,
        result: dict[str, Any] | None = None,
        tenant_id: str | None = None,
        role: str = "platform_admin",
    ) -> dict[str, Any] | None:
        _ = role
        now = datetime.now(UTC).isoformat()
        where = "WHERE checkpoint_id = ?"
        params: list[Any] = [
            status,
            reviewer,
            decision_comment,
            json.dumps(result, ensure_ascii=False) if result is not None else None,
            now,
            checkpoint_id,
        ]
        if tenant_id is not None:
            where += " AND tenant_id = ?"
            params.append(tenant_id)
        with self._lock:
            self._conn.execute(
                f"""
                UPDATE tool_approval_checkpoints
                SET status = ?,
                    reviewer = COALESCE(?, reviewer),
                    decision_comment = COALESCE(?, decision_comment),
                    result_json = COALESCE(?, result_json),
                    updated_at = ?
                {where}
                """,
                tuple(params),
            )
            self._conn.commit()
        return self.get_tool_checkpoint(checkpoint_id, tenant_id=tenant_id)

    def list_tool_checkpoints(
        self, limit: int = 50, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if tenant_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM tool_approval_checkpoints WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tool_approval_checkpoints ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            item = self._row_to_checkpoint(r)
            item.pop("loop_messages", None)  # 列表接口不暴露大消息栈
            out.append(item)
        return out

    def upsert_runtime_mcp_server(
        self,
        *,
        server_id: str,
        name: str,
        url: str,
        transport: str = "streamable-http",
        owner_scope: str = "user",
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
        default_risk_level: str = "read",
        encrypted_headers: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO runtime_mcp_servers (
                    server_id, name, url, transport, owner_scope, tenant_id, owner_user_id,
                    default_risk_level, encrypted_headers, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server_id) DO UPDATE SET
                    name = excluded.name,
                    url = excluded.url,
                    default_risk_level = excluded.default_risk_level,
                    encrypted_headers = CASE WHEN excluded.encrypted_headers != ''
                                             THEN excluded.encrypted_headers ELSE runtime_mcp_servers.encrypted_headers END,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                WHERE runtime_mcp_servers.tenant_id = excluded.tenant_id
                  AND runtime_mcp_servers.owner_user_id = excluded.owner_user_id
                """,
                (
                    server_id,
                    name,
                    url,
                    transport,
                    owner_scope,
                    tenant_id,
                    owner_user_id,
                    default_risk_level,
                    encrypted_headers,
                    1 if enabled else 0,
                    now,
                    now,
                ),
            )
            if cur.rowcount == 0:
                raise PermissionError(
                    f"Runtime MCP server '{server_id}' belongs to another owner or tenant."
                )
        row = (
            self.get_runtime_mcp_server(server_id, tenant_id=tenant_id, user_id=owner_user_id) or {}
        )
        row.pop("encrypted_headers", None)
        return row

    def get_runtime_mcp_server(
        self,
        server_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            if tenant_id is not None:
                r = self._conn.execute(
                    "SELECT * FROM runtime_mcp_servers WHERE server_id = ? AND tenant_id = ?",
                    (server_id, tenant_id),
                ).fetchone()
            else:
                r = self._conn.execute(
                    "SELECT * FROM runtime_mcp_servers WHERE server_id = ?",
                    (server_id,),
                ).fetchone()
        if not r:
            return None
        if user_id is not None and r["owner_scope"] == "user" and r["owner_user_id"] != user_id:
            return None
        return {
            "server_id": r["server_id"],
            "name": r["name"],
            "url": r["url"],
            "transport": r["transport"],
            "owner_scope": r["owner_scope"],
            "tenant_id": r["tenant_id"],
            "owner_user_id": r["owner_user_id"],
            "default_risk_level": r["default_risk_level"],
            "encrypted_headers": r["encrypted_headers"],
            "has_auth_headers": bool(r["encrypted_headers"]),
            "enabled": bool(r["enabled"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def list_runtime_mcp_servers(
        self,
        *,
        tenant_id: str = "default",
        user_id: str | None = None,
        include_all_tenant: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if include_all_tenant or user_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM runtime_mcp_servers WHERE tenant_id = ? ORDER BY created_at DESC",
                    (tenant_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM runtime_mcp_servers
                    WHERE tenant_id = ? AND (owner_scope = 'tenant' OR owner_user_id = ?)
                    ORDER BY created_at DESC
                    """,
                    (tenant_id, user_id),
                ).fetchall()
        return [
            {
                "server_id": r["server_id"],
                "name": r["name"],
                "url": r["url"],
                "transport": r["transport"],
                "owner_scope": r["owner_scope"],
                "tenant_id": r["tenant_id"],
                "owner_user_id": r["owner_user_id"],
                "default_risk_level": r["default_risk_level"],
                "has_auth_headers": bool(r["encrypted_headers"]),
                "enabled": bool(r["enabled"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def delete_runtime_mcp_server(
        self,
        server_id: str,
        *,
        tenant_id: str = "default",
        owner_user_id: str | None = None,
        is_admin: bool = False,
    ) -> bool:
        with self._lock:
            if is_admin:
                cur = self._conn.execute(
                    "DELETE FROM runtime_mcp_servers WHERE server_id = ? AND tenant_id = ?",
                    (server_id, tenant_id),
                )
            else:
                cur = self._conn.execute(
                    "DELETE FROM runtime_mcp_servers WHERE server_id = ? AND tenant_id = ? AND owner_user_id = ?",
                    (server_id, tenant_id, owner_user_id or ""),
                )
            self._conn.commit()
            return cur.rowcount > 0

    # ==================== v7.0 动态模型供应商注册表（AES-256-GCM 凭据加密 + 热重载） ====================

    @staticmethod
    def _row_to_llm_provider(
        r: sqlite3.Row, *, include_secret: bool = False
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "provider_id": r["provider_id"],
            "tenant_id": r["tenant_id"],
            "name": r["name"],
            "provider_type": r["provider_type"],
            "base_url": r["base_url"],
            "has_api_key": bool(r["encrypted_api_key"]),
            "api_key_masked": r["api_key_masked"],
            "models": json.loads(r["models_json"] or "[]"),
            "default_model": r["default_model"],
            "is_default": bool(r["is_default"]),
            "is_cloud": bool(r["is_cloud"]),
            "enabled": bool(r["enabled"]),
            "last_test_status": r["last_test_status"],
            "last_test_latency_ms": float(r["last_test_latency_ms"])
            if r["last_test_latency_ms"] is not None
            else None,
            "last_test_error": r["last_test_error"],
            "last_tested_at": r["last_tested_at"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        if include_secret:
            item["encrypted_api_key"] = r["encrypted_api_key"]
        return item

    def upsert_llm_provider(
        self,
        *,
        provider_id: str,
        tenant_id: str = "default",
        name: str,
        provider_type: str = "openai_compat",
        base_url: str = "",
        encrypted_api_key: str = "",
        api_key_masked: str = "",
        clear_api_key: bool = False,
        models: list[str] | None = None,
        default_model: str = "",
        is_default: bool = False,
        is_cloud: bool = True,
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        clean_models = [str(m).strip() for m in (models or []) if str(m).strip()]
        eff_default_model = default_model.strip() or (clean_models[0] if clean_models else "")
        if eff_default_model and eff_default_model not in clean_models:
            clean_models.insert(0, eff_default_model)
        with self._lock, self._conn:
            if is_default:
                self._conn.execute(
                    "UPDATE llm_providers SET is_default = 0 WHERE tenant_id = ? AND provider_id != ?",
                    (tenant_id, provider_id),
                )
            cur = self._conn.execute(
                """
                INSERT INTO llm_providers (
                    provider_id, tenant_id, name, provider_type, base_url,
                    encrypted_api_key, api_key_masked, models_json, default_model,
                    is_default, is_cloud, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_id) DO UPDATE SET
                    name = excluded.name,
                    provider_type = excluded.provider_type,
                    base_url = excluded.base_url,
                    encrypted_api_key = CASE
                        WHEN ? = 1 THEN ''
                        WHEN excluded.encrypted_api_key != '' THEN excluded.encrypted_api_key
                        ELSE llm_providers.encrypted_api_key
                    END,
                    api_key_masked = CASE
                        WHEN ? = 1 THEN ''
                        WHEN excluded.encrypted_api_key != '' THEN excluded.api_key_masked
                        ELSE llm_providers.api_key_masked
                    END,
                    models_json = excluded.models_json,
                    default_model = excluded.default_model,
                    is_default = excluded.is_default,
                    is_cloud = excluded.is_cloud,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                WHERE llm_providers.tenant_id = excluded.tenant_id
                """,
                (
                    provider_id,
                    tenant_id,
                    name.strip(),
                    provider_type,
                    base_url.strip(),
                    encrypted_api_key,
                    api_key_masked,
                    json.dumps(clean_models, ensure_ascii=False),
                    eff_default_model,
                    1 if is_default else 0,
                    1 if is_cloud else 0,
                    1 if enabled else 0,
                    now,
                    now,
                    1 if clear_api_key else 0,
                    1 if clear_api_key else 0,
                ),
            )
            if cur.rowcount == 0:
                raise PermissionError(
                    f"LLM provider '{provider_id}' belongs to another tenant."
                )
        return self.get_llm_provider(provider_id, tenant_id=tenant_id) or {"provider_id": provider_id}

    def get_llm_provider(
        self,
        provider_id: str,
        *,
        tenant_id: str | None = None,
        include_secret: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            if tenant_id is not None:
                r = self._conn.execute(
                    "SELECT * FROM llm_providers WHERE provider_id = ? AND tenant_id = ?",
                    (provider_id, tenant_id),
                ).fetchone()
            else:
                r = self._conn.execute(
                    "SELECT * FROM llm_providers WHERE provider_id = ?",
                    (provider_id,),
                ).fetchone()
        return self._row_to_llm_provider(r, include_secret=include_secret) if r else None

    def list_llm_providers(
        self,
        *,
        tenant_id: str = "default",
        enabled_only: bool = False,
        include_secret: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if enabled_only:
                rows = self._conn.execute(
                    "SELECT * FROM llm_providers WHERE tenant_id = ? AND enabled = 1 ORDER BY is_default DESC, updated_at DESC",
                    (tenant_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM llm_providers WHERE tenant_id = ? ORDER BY is_default DESC, updated_at DESC",
                    (tenant_id,),
                ).fetchall()
        return [self._row_to_llm_provider(r, include_secret=include_secret) for r in rows]

    def delete_llm_provider(
        self,
        provider_id: str,
        *,
        tenant_id: str = "default",
    ) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM llm_providers WHERE provider_id = ? AND tenant_id = ?",
                (provider_id, tenant_id),
            )
            return cur.rowcount > 0

    def update_llm_provider_health(
        self,
        provider_id: str,
        *,
        tenant_id: str = "default",
        status: str,
        latency_ms: float | None = None,
        error: str = "",
    ) -> dict[str, Any] | None:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE llm_providers
                SET last_test_status = ?,
                    last_test_latency_ms = ?,
                    last_test_error = ?,
                    last_tested_at = ?,
                    updated_at = ?
                WHERE provider_id = ? AND tenant_id = ?
                """,
                (status[:32], latency_ms, error[:500], now, now, provider_id, tenant_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_llm_provider(provider_id, tenant_id=tenant_id)

    # ==================== v7.0 Phase 2 知识库集合/文档管理与 BYOD 离线日志包 ====================

    @staticmethod
    def _row_to_kb_collection(r: sqlite3.Row) -> dict[str, Any]:
        d = {
            "collection_id": r["collection_id"],
            "tenant_id": r["tenant_id"],
            "slug": r["slug"],
            "name": r["name"],
            "description": r["description"],
            "default_security_level": int(r["default_security_level"]),
            "allowed_depts": json.loads(r["allowed_depts_json"] or '["public"]'),
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        col_names = set(r.keys())
        if "document_count" in col_names:
            d["document_count"] = int(r["document_count"] or 0)
        if "total_chunks" in col_names:
            d["total_chunks"] = int(r["total_chunks"] or 0)
        return d

    def upsert_kb_collection(
        self,
        *,
        collection_id: str,
        tenant_id: str,
        slug: str,
        name: str,
        description: str = "",
        default_security_level: int = 0,
        allowed_depts: list[str] | None = None,
        created_by: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        depts = [str(d).strip().lower() for d in (allowed_depts or ["public"]) if str(d).strip()]
        if not depts:
            depts = ["public"]
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO kb_collections (
                    collection_id, tenant_id, slug, name, description,
                    default_security_level, allowed_depts_json, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(collection_id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    default_security_level = excluded.default_security_level,
                    allowed_depts_json = excluded.allowed_depts_json,
                    updated_at = excluded.updated_at
                WHERE kb_collections.tenant_id = excluded.tenant_id
                """,
                (
                    collection_id,
                    tenant_id,
                    slug,
                    name.strip(),
                    description.strip()[:500],
                    int(default_security_level),
                    json.dumps(depts, ensure_ascii=False),
                    created_by,
                    now,
                    now,
                ),
            )
            if cur.rowcount == 0:
                raise PermissionError(f"Collection '{collection_id}' belongs to another tenant.")
        return self.get_kb_collection(collection_id, tenant_id=tenant_id) or {
            "collection_id": collection_id
        }

    def get_kb_collection(
        self, collection_id: str, *, tenant_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            if tenant_id is not None:
                r = self._conn.execute(
                    """
                    SELECT c.*,
                           (SELECT COUNT(*) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS document_count,
                           (SELECT COALESCE(SUM(d.chunk_count), 0) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS total_chunks
                    FROM kb_collections c
                    WHERE c.collection_id = ? AND c.tenant_id = ?
                    """,
                    (collection_id, tenant_id),
                ).fetchone()
            else:
                r = self._conn.execute(
                    "SELECT * FROM kb_collections WHERE collection_id = ?", (collection_id,)
                ).fetchone()
        return self._row_to_kb_collection(r) if r else None

    def get_kb_collection_by_slug(
        self, slug: str, *, tenant_id: str = "default"
    ) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS document_count,
                       (SELECT COALESCE(SUM(d.chunk_count), 0) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS total_chunks
                FROM kb_collections c
                WHERE c.tenant_id = ? AND c.slug = ?
                """,
                (tenant_id, slug),
            ).fetchone()
        return self._row_to_kb_collection(r) if r else None

    def list_kb_collections(self, *, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS document_count,
                       (SELECT COALESCE(SUM(d.chunk_count), 0) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS total_chunks
                FROM kb_collections c
                WHERE c.tenant_id = ?
                ORDER BY c.updated_at DESC
                """,
                (tenant_id,),
            ).fetchall()
        return [self._row_to_kb_collection(r) for r in rows]

    def delete_kb_collection(self, collection_id: str, *, tenant_id: str = "default") -> bool:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM kb_documents WHERE collection_id = ? AND tenant_id = ?",
                (collection_id, tenant_id),
            )
            cur = self._conn.execute(
                "DELETE FROM kb_collections WHERE collection_id = ? AND tenant_id = ?",
                (collection_id, tenant_id),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_kb_document(
        r: sqlite3.Row, *, include_storage_path: bool = False
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "doc_id": r["doc_id"],
            "tenant_id": r["tenant_id"],
            "collection_id": r["collection_id"],
            "filename": r["filename"],
            "logical_source_file": r["logical_source_file"],
            "content_type": r["content_type"],
            "byte_size": int(r["byte_size"] or 0),
            "sha256": r["sha256"],
            "security_level": int(r["security_level"] or 0),
            "allowed_depts": json.loads(r["allowed_depts_json"] or '["public"]'),
            "status": r["status"],
            "chunk_count": int(r["chunk_count"] or 0),
            "index_mode": r["index_mode"],
            "error_message": r["error_message"],
            "uploaded_by": r["uploaded_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        if include_storage_path:
            item["storage_path"] = r["storage_path"]
        return item

    def upsert_kb_document(
        self,
        *,
        doc_id: str,
        tenant_id: str,
        collection_id: str,
        filename: str,
        logical_source_file: str,
        content_type: str = "",
        byte_size: int = 0,
        sha256: str = "",
        security_level: int = 0,
        allowed_depts: list[str] | None = None,
        status: str = "indexed",
        chunk_count: int = 0,
        index_mode: str = "",
        error_message: str = "",
        storage_path: str = "",
        uploaded_by: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        depts = [str(d).strip().lower() for d in (allowed_depts or ["public"]) if str(d).strip()]
        if not depts:
            depts = ["public"]
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO kb_documents (
                    doc_id, tenant_id, collection_id, filename, logical_source_file,
                    content_type, byte_size, sha256, security_level, allowed_depts_json,
                    status, chunk_count, index_mode, error_message, storage_path,
                    uploaded_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    status = excluded.status,
                    chunk_count = excluded.chunk_count,
                    index_mode = excluded.index_mode,
                    error_message = excluded.error_message,
                    security_level = excluded.security_level,
                    allowed_depts_json = excluded.allowed_depts_json,
                    updated_at = excluded.updated_at
                WHERE kb_documents.tenant_id = excluded.tenant_id
                """,
                (
                    doc_id,
                    tenant_id,
                    collection_id,
                    filename,
                    logical_source_file,
                    content_type,
                    int(byte_size),
                    sha256,
                    int(security_level),
                    json.dumps(depts, ensure_ascii=False),
                    status,
                    int(chunk_count),
                    index_mode,
                    error_message[:500],
                    storage_path,
                    uploaded_by,
                    now,
                    now,
                ),
            )
            if cur.rowcount == 0:
                raise PermissionError(f"KB document '{doc_id}' belongs to another tenant.")
        return self.get_kb_document(doc_id, tenant_id=tenant_id) or {"doc_id": doc_id}

    def get_kb_document(
        self,
        doc_id: str,
        *,
        tenant_id: str | None = None,
        include_storage_path: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            if tenant_id is not None:
                r = self._conn.execute(
                    "SELECT * FROM kb_documents WHERE doc_id = ? AND tenant_id = ?",
                    (doc_id, tenant_id),
                ).fetchone()
            else:
                r = self._conn.execute(
                    "SELECT * FROM kb_documents WHERE doc_id = ?", (doc_id,)
                ).fetchone()
        return self._row_to_kb_document(r, include_storage_path=include_storage_path) if r else None

    def list_kb_documents(
        self,
        *,
        tenant_id: str = "default",
        collection_id: str | None = None,
        limit: int = 200,
        include_storage_path: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if collection_id:
                rows = self._conn.execute(
                    "SELECT * FROM kb_documents WHERE tenant_id = ? AND collection_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, collection_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM kb_documents WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
        return [
            self._row_to_kb_document(r, include_storage_path=include_storage_path) for r in rows
        ]

    def delete_kb_document(self, doc_id: str, *, tenant_id: str = "default") -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM kb_documents WHERE doc_id = ? AND tenant_id = ?",
                (doc_id, tenant_id),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_log_bundle(
        r: sqlite3.Row, *, include_storage_path: bool = False
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "bundle_id": r["bundle_id"],
            "tenant_id": r["tenant_id"],
            "owner_user_id": r["owner_user_id"],
            "name": r["name"],
            "source_filename": r["source_filename"],
            "file_count": int(r["file_count"] or 0),
            "total_bytes": int(r["total_bytes"] or 0),
            "last_health_status": r["last_health_status"],
            "last_summary": json.loads(r["last_summary_json"] or "{}"),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        if include_storage_path:
            item["storage_dir"] = r["storage_dir"]
        return item

    def upsert_user_log_bundle(
        self,
        *,
        bundle_id: str,
        tenant_id: str,
        owner_user_id: str,
        name: str,
        source_filename: str,
        file_count: int = 0,
        total_bytes: int = 0,
        storage_dir: str = "",
        last_health_status: str = "",
        last_summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO user_log_bundles (
                    bundle_id, tenant_id, owner_user_id, name, source_filename,
                    file_count, total_bytes, storage_dir, last_health_status,
                    last_summary_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bundle_id) DO UPDATE SET
                    name = excluded.name,
                    last_health_status = excluded.last_health_status,
                    last_summary_json = excluded.last_summary_json,
                    updated_at = excluded.updated_at
                WHERE user_log_bundles.tenant_id = excluded.tenant_id
                  AND user_log_bundles.owner_user_id = excluded.owner_user_id
                """,
                (
                    bundle_id,
                    tenant_id,
                    owner_user_id,
                    name.strip(),
                    source_filename,
                    int(file_count),
                    int(total_bytes),
                    storage_dir,
                    last_health_status,
                    json.dumps(last_summary or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            if cur.rowcount == 0:
                raise PermissionError(f"Log bundle '{bundle_id}' belongs to another user.")
        return self.get_user_log_bundle(
            bundle_id, tenant_id=tenant_id, owner_user_id=owner_user_id
        ) or {"bundle_id": bundle_id}

    def get_user_log_bundle(
        self,
        bundle_id: str,
        *,
        tenant_id: str,
        owner_user_id: str | None = None,
        role: str = "viewer",
        include_storage_path: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM user_log_bundles WHERE bundle_id = ? AND tenant_id = ?",
                (bundle_id, tenant_id),
            ).fetchone()
        if not r:
            return None
        if (
            owner_user_id is not None
            and role != "platform_admin"
            and r["owner_user_id"] != owner_user_id
        ):
            return None
        return self._row_to_log_bundle(r, include_storage_path=include_storage_path)

    def list_user_log_bundles(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        role: str = "viewer",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if role == "platform_admin":
                rows = self._conn.execute(
                    "SELECT * FROM user_log_bundles WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM user_log_bundles WHERE tenant_id = ? AND owner_user_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, owner_user_id, limit),
                ).fetchall()
        return [self._row_to_log_bundle(r, include_storage_path=False) for r in rows]

    def delete_user_log_bundle(
        self,
        bundle_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        role: str = "viewer",
    ) -> bool:
        with self._lock, self._conn:
            if role == "platform_admin":
                cur = self._conn.execute(
                    "DELETE FROM user_log_bundles WHERE bundle_id = ? AND tenant_id = ?",
                    (bundle_id, tenant_id),
                )
            else:
                cur = self._conn.execute(
                    "DELETE FROM user_log_bundles WHERE bundle_id = ? AND tenant_id = ? AND owner_user_id = ?",
                    (bundle_id, tenant_id, owner_user_id),
                )
            return cur.rowcount > 0

    def save_message_feedback(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        message_id: str,
        rating: int,
        reason: str = "",
        model_name: str = "",
        plugins: list[str] | None = None,
    ) -> dict[str, Any]:
        fid = f"fb_{uuid.uuid4().hex[:10]}"
        now = datetime.now(UTC).isoformat()
        clamped = 1 if rating >= 0 else -1
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO message_feedback (
                    feedback_id, tenant_id, user_id, session_id, message_id,
                    rating, reason, model_name, plugins_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    tenant_id,
                    user_id,
                    session_id,
                    str(message_id),
                    clamped,
                    reason[:400],
                    model_name,
                    json.dumps(plugins or [], ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()
        return {"feedback_id": fid, "rating": clamped, "created_at": now}

    def get_feedback_summary(self, tenant_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if tenant_id is not None:
                rows = self._conn.execute(
                    "SELECT rating FROM message_feedback WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT rating FROM message_feedback").fetchall()
        pos = sum(1 for r in rows if int(r["rating"]) > 0)
        neg = sum(1 for r in rows if int(r["rating"]) < 0)
        tot = pos + neg
        return {
            "positive": pos,
            "negative": neg,
            "total": tot,
            "satisfaction_pct": round(pos / tot * 100.0, 1) if tot else 100.0,
        }

    def list_message_feedback(
        self, *, limit: int = 200, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if tenant_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM message_feedback WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM message_feedback ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "feedback_id": r["feedback_id"],
                "tenant_id": r["tenant_id"],
                "user_id": r["user_id"],
                "session_id": r["session_id"],
                "message_id": r["message_id"],
                "rating": int(r["rating"]),
                "reason": r["reason"],
                "model_name": r["model_name"],
                "plugins": json.loads(r["plugins_json"] or "[]"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def get_ops_overview_stats(self, *, tenant_id: str | None = None) -> dict[str, Any]:
        """汇总只读可观测性监控后台所需的全链路聚合指标（支持按 tenant_id 隔离统计）。"""
        t_where = " WHERE tenant_id = ?" if tenant_id is not None else ""
        t_params: tuple[Any, ...] = (tenant_id,) if tenant_id is not None else ()
        with self._lock:
            agg = self._conn.execute(
                f"""
                SELECT COUNT(*) AS total_req,
                       COALESCE(SUM(CASE WHEN cache_hit != 0 THEN 1 ELSE 0 END), 0) AS cache_hits,
                       COALESCE(SUM(CASE WHEN verified IS NOT NULL THEN 1 ELSE 0 END), 0) AS ver_total,
                       COALESCE(SUM(CASE WHEN verified != 0 THEN 1 ELSE 0 END), 0) AS ver_pass,
                       COALESCE(AVG(latency_ms), 0.0) AS avg_ms,
                       COALESCE(SUM(COALESCE(total_tokens, 0)), 0) AS tok_sum
                FROM request_traces{t_where}
                """,
                t_params,
            ).fetchone()
            total_req = int(agg["total_req"] or 0) if agg else 0
            p95_ms = 0.0
            if total_req > 0:
                p95_off = int(0.95 * (total_req - 1))
                p95_row = self._conn.execute(
                    f"SELECT latency_ms FROM request_traces{t_where} ORDER BY latency_ms ASC LIMIT 1 OFFSET ?",
                    (*t_params, p95_off),
                ).fetchone()
                if p95_row is not None:
                    p95_ms = round(float(p95_row["latency_ms"] or 0.0), 2)
            approvals = self._conn.execute(
                f"SELECT status, COUNT(*) AS cnt FROM approval_tickets{t_where} GROUP BY status",
                t_params,
            ).fetchall()
            tool_ckpts = self._conn.execute(
                f"SELECT status, COUNT(*) AS cnt FROM tool_approval_checkpoints{t_where} GROUP BY status",
                t_params,
            ).fetchall()
            incidents = self._conn.execute(
                f"SELECT COUNT(*) AS cnt, AVG(noise_reduction_pct) AS avg_nr, SUM(raw_event_count) AS raw_sum FROM incident_records{t_where}",
                t_params,
            ).fetchone()
            ingests = self._conn.execute(
                f"SELECT status, COUNT(*) AS cnt FROM ingest_jobs{t_where} GROUP BY status",
                t_params,
            ).fetchall()
            sess_cnt = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM chat_sessions{t_where}",
                t_params,
            ).fetchone()
            users_sql = (
                "SELECT COUNT(*) AS cnt FROM users WHERE is_active = 1 AND tenant_id = ?"
                if tenant_id
                else "SELECT COUNT(*) AS cnt FROM users WHERE is_active = 1"
            )
            users_cnt = self._conn.execute(users_sql, t_params).fetchone()
            mcp_sql = (
                "SELECT COUNT(*) AS cnt FROM runtime_mcp_servers WHERE enabled = 1 AND tenant_id = ?"
                if tenant_id
                else "SELECT COUNT(*) AS cnt FROM runtime_mcp_servers WHERE enabled = 1"
            )
            mcp_cnt = self._conn.execute(mcp_sql, t_params).fetchone()

        cache_hits = int(agg["cache_hits"] or 0) if agg else 0
        ver_total = int(agg["ver_total"] or 0) if agg else 0
        ver_pass = int(agg["ver_pass"] or 0) if agg else 0
        avg_ms = round(float(agg["avg_ms"] or 0.0), 2) if agg and total_req else 0.0
        tok_sum = int(agg["tok_sum"] or 0) if agg else 0
        appr_map: dict[str, int] = {r["status"]: int(r["cnt"]) for r in approvals}
        for r in tool_ckpts:
            appr_map[r["status"]] = appr_map.get(r["status"], 0) + int(r["cnt"])

        return {
            "total_requests": total_req,
            "cache_hits": cache_hits,
            "cache_hit_rate_pct": round(cache_hits / total_req * 100.0, 1) if total_req else 0.0,
            "verified_total": ver_total,
            "verifier_pass_rate_pct": round(ver_pass / ver_total * 100.0, 1)
            if ver_total
            else 100.0,
            "avg_latency_ms": avg_ms,
            "p95_latency_ms": p95_ms,
            "total_tokens": tok_sum,
            "approvals_by_status": appr_map,
            "incidents_count": int(incidents["cnt"] or 0) if incidents else 0,
            "incidents_raw_events": int(incidents["raw_sum"] or 0) if incidents else 0,
            "incidents_avg_noise_reduction_pct": round(float(incidents["avg_nr"] or 0.0), 2)
            if incidents
            else 0.0,
            "ingest_jobs_by_status": {r["status"]: int(r["cnt"]) for r in ingests},
            "active_sessions": int(sess_cnt["cnt"] or 0) if sess_cnt else 0,
            "active_users": int(users_cnt["cnt"] or 0) if users_cnt else 0,
            "runtime_mcp_count": int(mcp_cnt["cnt"] or 0) if mcp_cnt else 0,
            "feedback": self.get_feedback_summary(tenant_id=tenant_id),
        }

    def get_ops_timeseries(
        self,
        *,
        tenant_id: str | None = None,
        window_hours: int = 24,
        bucket: str = "hour",
    ) -> dict[str, Any]:
        """按小时/按天聚合真实运行时序指标（请求量、延迟 P50/P95、Token、工具错误与审批队列）。"""
        eff_hours = max(1, min(int(window_hours), 24 * 90))
        now_utc = datetime.now(UTC)
        cutoff_iso = (now_utc - timedelta(hours=eff_hours + 24)).isoformat()
        with self._lock:
            if tenant_id is not None:
                tr_rows = self._conn.execute(
                    """
                    SELECT created_at, endpoint, provider, model, cache_hit, verified, latency_ms, total_tokens
                    FROM request_traces
                    WHERE tenant_id = ? AND created_at >= ?
                    ORDER BY created_at ASC
                    LIMIT 20000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                ckpt_rows = self._conn.execute(
                    """
                    SELECT status, created_at FROM tool_approval_checkpoints
                    WHERE tenant_id = ? AND (created_at >= ? OR status = 'pending')
                    LIMIT 5000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                appr_rows = self._conn.execute(
                    """
                    SELECT status, created_at FROM approval_tickets
                    WHERE tenant_id = ? AND (created_at >= ? OR status = 'pending')
                    LIMIT 5000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                ev_rows = self._conn.execute(
                    """
                    SELECT event_type, payload_json, created_at FROM session_events
                    WHERE tenant_id = ? AND created_at >= ?
                    LIMIT 20000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                ing_rows = self._conn.execute(
                    "SELECT status FROM ingest_jobs WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchall()
            else:
                tr_rows = self._conn.execute(
                    """
                    SELECT created_at, endpoint, provider, model, cache_hit, verified, latency_ms, total_tokens
                    FROM request_traces
                    WHERE created_at >= ?
                    ORDER BY created_at ASC
                    LIMIT 20000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                ckpt_rows = self._conn.execute(
                    """
                    SELECT status, created_at FROM tool_approval_checkpoints
                    WHERE created_at >= ? OR status = 'pending'
                    LIMIT 5000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                appr_rows = self._conn.execute(
                    """
                    SELECT status, created_at FROM approval_tickets
                    WHERE created_at >= ? OR status = 'pending'
                    LIMIT 5000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                ev_rows = self._conn.execute(
                    """
                    SELECT event_type, payload_json, created_at FROM session_events
                    WHERE created_at >= ?
                    LIMIT 20000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                ing_rows = self._conn.execute("SELECT status FROM ingest_jobs").fetchall()

        traces = [dict(r) for r in tr_rows]
        approvals = [dict(r) for r in ckpt_rows] + [dict(r) for r in appr_rows]
        session_events = [
            {
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in ev_rows
        ]
        ingest_jobs = [dict(r) for r in ing_rows]
        return build_ops_timeseries_rollup(
            traces=traces,
            approvals=approvals,
            session_events=session_events,
            ingest_jobs=ingest_jobs,
            window_hours=eff_hours,
            bucket=bucket,
            now=now_utc,
        )

    # ==================== v7.0 Phase 3 项目工作区、自定义寄存器字典、问题单与南向连接 ====================

    @staticmethod
    def _row_to_project(r: sqlite3.Row) -> dict[str, Any]:
        col_names = set(r.keys())
        d: dict[str, Any] = {
            "project_id": r["project_id"],
            "tenant_id": r["tenant_id"],
            "slug": r["slug"],
            "name": r["name"],
            "description": r["description"],
            "repo_path": r["repo_path"],
            "repo_git_url": r["repo_git_url"],
            "kb_collection_ids": json.loads(r["kb_collection_ids_json"] or "[]"),
            "default_plugins": json.loads(r["default_plugins_json"] or "[]"),
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        if "register_count" in col_names:
            d["register_count"] = int(r["register_count"] or 0)
        if "ticket_count" in col_names:
            d["ticket_count"] = int(r["ticket_count"] or 0)
        if "connection_count" in col_names:
            d["connection_count"] = int(r["connection_count"] or 0)
        return d

    def upsert_project(
        self,
        *,
        project_id: str,
        tenant_id: str,
        slug: str,
        name: str,
        description: str = "",
        repo_path: str = "",
        repo_git_url: str = "",
        kb_collection_ids: list[str] | None = None,
        default_plugins: list[str] | None = None,
        created_by: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        kb_json = json.dumps(list(kb_collection_ids or []), ensure_ascii=False)
        plg_json = json.dumps(list(default_plugins or []), ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO projects (
                    project_id, tenant_id, slug, name, description, repo_path, repo_git_url,
                    kb_collection_ids_json, default_plugins_json, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    repo_path = excluded.repo_path,
                    repo_git_url = excluded.repo_git_url,
                    kb_collection_ids_json = excluded.kb_collection_ids_json,
                    default_plugins_json = excluded.default_plugins_json,
                    updated_at = excluded.updated_at
                WHERE projects.tenant_id = excluded.tenant_id
                """,
                (
                    project_id,
                    tenant_id,
                    slug,
                    name[:80],
                    description[:500],
                    repo_path[:512],
                    repo_git_url[:512],
                    kb_json,
                    plg_json,
                    created_by,
                    now,
                    now,
                ),
            )
        return self.get_project(project_id, tenant_id=tenant_id) or {
            "project_id": project_id,
            "tenant_id": tenant_id,
            "slug": slug,
            "name": name,
        }

    def get_project(self, project_id: str, *, tenant_id: str = "default") -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT p.*,
                       (SELECT COUNT(*) FROM project_register_defs r
                        WHERE r.project_id = p.project_id AND r.tenant_id = p.tenant_id) AS register_count,
                       (SELECT COUNT(*) FROM project_tickets t
                        WHERE t.project_id = p.project_id AND t.tenant_id = p.tenant_id) AS ticket_count,
                       (SELECT COUNT(*) FROM southbound_connections c
                        WHERE c.project_id = p.project_id AND c.tenant_id = p.tenant_id) AS connection_count
                FROM projects p
                WHERE p.project_id = ? AND p.tenant_id = ?
                """,
                (project_id, tenant_id),
            ).fetchone()
        return self._row_to_project(row) if row else None

    def get_project_by_slug(self, slug: str, *, tenant_id: str = "default") -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM projects WHERE slug = ? AND tenant_id = ?",
                (slug, tenant_id),
            ).fetchone()
        return self._row_to_project(row) if row else None

    def list_projects(self, *, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT p.*,
                       (SELECT COUNT(*) FROM project_register_defs r
                        WHERE r.project_id = p.project_id AND r.tenant_id = p.tenant_id) AS register_count,
                       (SELECT COUNT(*) FROM project_tickets t
                        WHERE t.project_id = p.project_id AND t.tenant_id = p.tenant_id) AS ticket_count,
                       (SELECT COUNT(*) FROM southbound_connections c
                        WHERE c.project_id = p.project_id AND c.tenant_id = p.tenant_id) AS connection_count
                FROM projects p
                WHERE p.tenant_id = ?
                ORDER BY p.updated_at DESC
                """,
                (tenant_id,),
            ).fetchall()
        return [self._row_to_project(r) for r in rows]

    def delete_project(self, project_id: str, *, tenant_id: str = "default") -> bool:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM project_register_defs WHERE project_id = ? AND tenant_id = ?",
                (project_id, tenant_id),
            )
            self._conn.execute(
                "DELETE FROM project_tickets WHERE project_id = ? AND tenant_id = ?",
                (project_id, tenant_id),
            )
            self._conn.execute(
                "DELETE FROM southbound_connections WHERE project_id = ? AND tenant_id = ?",
                (project_id, tenant_id),
            )
            cur = self._conn.execute(
                "DELETE FROM projects WHERE project_id = ? AND tenant_id = ?",
                (project_id, tenant_id),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_register_def(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "reg_def_id": r["reg_def_id"],
            "tenant_id": r["tenant_id"],
            "project_id": r["project_id"],
            "schema_id": r["schema_id"],
            "device_name": r["device_name"],
            "register_name": r["register_name"],
            "address": r["address"],
            "bit_width": int(r["bit_width"] or 32),
            "read_only": bool(r["read_only"]),
            "source_format": r["source_format"],
            "source_filename": r["source_filename"],
            "datasheet_ref": r["datasheet_ref"],
            "fields": json.loads(r["fields_json"] or "[]"),
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def upsert_project_register_def(
        self,
        *,
        reg_def_id: str,
        tenant_id: str,
        project_id: str,
        schema_id: str,
        device_name: str,
        register_name: str,
        address: str,
        bit_width: int = 32,
        read_only: bool = False,
        source_format: str = "yaml",
        source_filename: str = "",
        datasheet_ref: str = "",
        fields: list[dict[str, Any]] | None = None,
        created_by: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        fields_json = json.dumps(list(fields or []), ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO project_register_defs (
                    reg_def_id, tenant_id, project_id, schema_id, device_name, register_name,
                    address, bit_width, read_only, source_format, source_filename, datasheet_ref,
                    fields_json, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, project_id, schema_id) DO UPDATE SET
                    device_name = excluded.device_name,
                    register_name = excluded.register_name,
                    address = excluded.address,
                    bit_width = excluded.bit_width,
                    read_only = excluded.read_only,
                    source_format = excluded.source_format,
                    source_filename = excluded.source_filename,
                    datasheet_ref = excluded.datasheet_ref,
                    fields_json = excluded.fields_json,
                    updated_at = excluded.updated_at
                """,
                (
                    reg_def_id,
                    tenant_id,
                    project_id,
                    schema_id,
                    device_name[:128],
                    register_name[:128],
                    address[:32],
                    int(bit_width),
                    1 if read_only else 0,
                    source_format[:16],
                    source_filename[:255],
                    datasheet_ref[:255],
                    fields_json,
                    created_by,
                    now,
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM project_register_defs WHERE tenant_id = ? AND project_id = ? AND schema_id = ?",
                (tenant_id, project_id, schema_id),
            ).fetchone()
        return self._row_to_register_def(row) if row else {"reg_def_id": reg_def_id, "schema_id": schema_id}

    def list_project_register_defs(
        self, *, tenant_id: str = "default", project_id: str
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM project_register_defs
                WHERE tenant_id = ? AND project_id = ?
                ORDER BY device_name ASC, address ASC, schema_id ASC
                """,
                (tenant_id, project_id),
            ).fetchall()
        return [self._row_to_register_def(r) for r in rows]

    def delete_project_register_def(
        self, reg_def_id: str, *, tenant_id: str = "default", project_id: str
    ) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM project_register_defs WHERE reg_def_id = ? AND tenant_id = ? AND project_id = ?",
                (reg_def_id, tenant_id, project_id),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_ticket(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "ticket_id": r["ticket_id"],
            "tenant_id": r["tenant_id"],
            "project_id": r["project_id"],
            "title": r["title"],
            "symptom": r["symptom"],
            "target_module": r["target_module"],
            "upstream_module": r["upstream_module"],
            "reported_version": r["reported_version"],
            "log_bundle_id": r["log_bundle_id"],
            "severity": r["severity"],
            "status": r["status"],
            "source": r["source"],
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def upsert_project_ticket(
        self,
        *,
        ticket_id: str,
        tenant_id: str,
        project_id: str,
        title: str,
        symptom: str = "",
        target_module: str = "",
        upstream_module: str = "",
        reported_version: str = "",
        log_bundle_id: str = "",
        severity: str = "medium",
        status: str = "open",
        source: str = "manual",
        created_by: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO project_tickets (
                    ticket_id, tenant_id, project_id, title, symptom, target_module, upstream_module,
                    reported_version, log_bundle_id, severity, status, source, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticket_id) DO UPDATE SET
                    title = excluded.title,
                    symptom = excluded.symptom,
                    target_module = excluded.target_module,
                    upstream_module = excluded.upstream_module,
                    reported_version = excluded.reported_version,
                    log_bundle_id = excluded.log_bundle_id,
                    severity = excluded.severity,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                WHERE project_tickets.tenant_id = excluded.tenant_id
                  AND project_tickets.project_id = excluded.project_id
                """,
                (
                    ticket_id,
                    tenant_id,
                    project_id,
                    title[:160],
                    symptom[:2000],
                    target_module[:80],
                    upstream_module[:80],
                    reported_version[:64],
                    log_bundle_id[:80],
                    severity[:24],
                    status[:24],
                    source[:64],
                    created_by,
                    now,
                    now,
                ),
            )
        return self.get_project_ticket(ticket_id, tenant_id=tenant_id) or {"ticket_id": ticket_id}

    def get_project_ticket(
        self, ticket_id: str, *, tenant_id: str = "default", project_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            if project_id:
                row = self._conn.execute(
                    "SELECT * FROM project_tickets WHERE ticket_id = ? AND tenant_id = ? AND project_id = ?",
                    (ticket_id, tenant_id, project_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM project_tickets WHERE ticket_id = ? AND tenant_id = ?",
                    (ticket_id, tenant_id),
                ).fetchone()
        return self._row_to_ticket(row) if row else None

    def list_project_tickets(
        self, *, tenant_id: str = "default", project_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._lock:
            if project_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM project_tickets
                    WHERE tenant_id = ? AND project_id = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (tenant_id, project_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM project_tickets
                    WHERE tenant_id = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (tenant_id, limit),
                ).fetchall()
        return [self._row_to_ticket(r) for r in rows]

    def delete_project_ticket(
        self, ticket_id: str, *, tenant_id: str = "default", project_id: str
    ) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM project_tickets WHERE ticket_id = ? AND tenant_id = ? AND project_id = ?",
                (ticket_id, tenant_id, project_id),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_southbound_conn(
        r: sqlite3.Row, *, include_secret: bool = False
    ) -> dict[str, Any]:
        d: dict[str, Any] = {
            "connection_id": r["connection_id"],
            "tenant_id": r["tenant_id"],
            "project_id": r["project_id"],
            "name": r["name"],
            "driver_type": r["driver_type"],
            "host": r["host"],
            "port": int(r["port"] or 22),
            "username": r["username"],
            "auth_kind": r["auth_kind"],
            "has_secret": bool(r["secret_encrypted"]),
            "secret_masked": r["secret_masked"],
            "readonly_whitelist": json.loads(r["readonly_whitelist_json"] or "[]"),
            "max_sessions": int(r["max_sessions"] or 3),
            "timeout_sec": float(r["timeout_sec"] or 15.0),
            "enabled": bool(r["enabled"]),
            "last_health_status": r["last_health_status"],
            "last_health_latency_ms": r["last_health_latency_ms"],
            "last_health_error": r["last_health_error"],
            "last_checked_at": r["last_checked_at"],
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        if include_secret:
            d["secret_encrypted"] = r["secret_encrypted"]
        return d

    def upsert_southbound_connection(
        self,
        *,
        connection_id: str,
        tenant_id: str,
        project_id: str = "",
        name: str,
        driver_type: str = "ssh",
        host: str = "",
        port: int = 22,
        username: str = "",
        auth_kind: str = "private_key",
        secret_encrypted: str | None = None,
        secret_masked: str | None = None,
        readonly_whitelist: list[str] | None = None,
        max_sessions: int = 3,
        timeout_sec: float = 15.0,
        enabled: bool = True,
        created_by: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        wl_json = json.dumps(list(readonly_whitelist or []), ensure_ascii=False)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT secret_encrypted, secret_masked FROM southbound_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, tenant_id),
            ).fetchone()
            eff_enc = (
                secret_encrypted
                if secret_encrypted is not None
                else (str(existing["secret_encrypted"]) if existing else "")
            )
            eff_mask = (
                secret_masked
                if secret_masked is not None
                else (str(existing["secret_masked"]) if existing else "")
            )
            self._conn.execute(
                """
                INSERT INTO southbound_connections (
                    connection_id, tenant_id, project_id, name, driver_type, host, port, username,
                    auth_kind, secret_encrypted, secret_masked, readonly_whitelist_json,
                    max_sessions, timeout_sec, enabled, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id) DO UPDATE SET
                    project_id = excluded.project_id,
                    name = excluded.name,
                    driver_type = excluded.driver_type,
                    host = excluded.host,
                    port = excluded.port,
                    username = excluded.username,
                    auth_kind = excluded.auth_kind,
                    secret_encrypted = excluded.secret_encrypted,
                    secret_masked = excluded.secret_masked,
                    readonly_whitelist_json = excluded.readonly_whitelist_json,
                    max_sessions = excluded.max_sessions,
                    timeout_sec = excluded.timeout_sec,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                WHERE southbound_connections.tenant_id = excluded.tenant_id
                """,
                (
                    connection_id,
                    tenant_id,
                    project_id,
                    name[:80],
                    driver_type[:32],
                    host[:255],
                    int(port),
                    username[:128],
                    auth_kind[:32],
                    eff_enc,
                    eff_mask,
                    wl_json,
                    max(1, min(int(max_sessions), 20)),
                    max(2.0, min(float(timeout_sec), 120.0)),
                    1 if enabled else 0,
                    created_by,
                    now,
                    now,
                ),
            )
        return self.get_southbound_connection(connection_id, tenant_id=tenant_id) or {
            "connection_id": connection_id
        }

    def get_southbound_connection(
        self,
        connection_id: str,
        *,
        tenant_id: str = "default",
        include_secret: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM southbound_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, tenant_id),
            ).fetchone()
        return self._row_to_southbound_conn(row, include_secret=include_secret) if row else None

    def list_southbound_connections(
        self,
        *,
        tenant_id: str = "default",
        project_id: str | None = None,
        include_secret: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if project_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM southbound_connections
                    WHERE tenant_id = ? AND (project_id = ? OR project_id = '')
                    ORDER BY updated_at DESC
                    """,
                    (tenant_id, project_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM southbound_connections
                    WHERE tenant_id = ?
                    ORDER BY updated_at DESC
                    """,
                    (tenant_id,),
                ).fetchall()
        return [self._row_to_southbound_conn(r, include_secret=include_secret) for r in rows]

    def delete_southbound_connection(
        self, connection_id: str, *, tenant_id: str = "default"
    ) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM southbound_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, tenant_id),
            )
            return cur.rowcount > 0

    def update_southbound_connection_health(
        self,
        connection_id: str,
        *,
        tenant_id: str = "default",
        status: str,
        latency_ms: float | None = None,
        error: str = "",
    ) -> dict[str, Any] | None:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE southbound_connections
                SET last_health_status = ?, last_health_latency_ms = ?, last_health_error = ?,
                    last_checked_at = ?, updated_at = ?
                WHERE connection_id = ? AND tenant_id = ?
                """,
                (status[:32], latency_ms, error[:500], now, now, connection_id, tenant_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_southbound_connection(connection_id, tenant_id=tenant_id)
