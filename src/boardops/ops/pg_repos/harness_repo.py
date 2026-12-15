"""PostgreSQL 16 跨会话长期记忆、工具审批检查点、外部 MCP、反馈与全局统计子仓储。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from boardops.ops.metrics_rollup import build_ops_timeseries_rollup


class PgHarnessRepoMixin:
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
            conn.execute(
                """
                INSERT INTO user_memories (memory_id, tenant_id, owner_user_id, content, tags_json, source_session_id, created_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
            rows = conn.execute(
                "SELECT * FROM user_memories WHERE tenant_id = %s AND owner_user_id = %s ORDER BY created_at DESC LIMIT 80",
                (tenant_id, owner_user_id),
            ).fetchall()
        q_tokens = [tok for tok in query.lower().split() if tok]
        scored: list[tuple[int, dict[str, Any]]] = []
        for r in rows:
            tg = r["tags_json"]
            item = {
                "memory_id": r["memory_id"],
                "content": r["content"],
                "tags": json.loads(tg) if isinstance(tg, str) else list(tg),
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
            conn.execute(
                """
                INSERT INTO tool_approval_checkpoints (
                    checkpoint_id, session_id, tenant_id, owner_user_id, status, plugin, tool_name,
                    arguments_json, risk_level, tainted, idempotency_key, loop_messages_json,
                    pending_call_id, acl_json, reviewer, decision_comment, result_json, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, 'pending', %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s, %s::jsonb, '', '', NULL, %s, %s)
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
                    bool(tainted),
                    idempotency_key,
                    json.dumps(loop_messages, ensure_ascii=False),
                    pending_call_id,
                    json.dumps(acl, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_tool_checkpoint(
            checkpoint_id, tenant_id=tenant_id, owner_user_id=owner_user_id
        ) or {"checkpoint_id": checkpoint_id}

    @staticmethod
    def _decode_checkpoint_row(r: dict[str, Any]) -> dict[str, Any]:
        def _j(v: Any, default: Any) -> Any:
            if v is None:
                return default
            return json.loads(v) if isinstance(v, str) else v

        return {
            "checkpoint_id": r["checkpoint_id"],
            "session_id": r["session_id"],
            "tenant_id": r["tenant_id"],
            "owner_user_id": r["owner_user_id"],
            "status": r["status"],
            "plugin": r["plugin"],
            "tool_name": r["tool_name"],
            "arguments": _j(r["arguments_json"], {}),
            "risk_level": r["risk_level"],
            "tainted": bool(r["tainted"]),
            "idempotency_key": r["idempotency_key"],
            "loop_messages": _j(r["loop_messages_json"], []),
            "pending_call_id": r["pending_call_id"],
            "acl": _j(r["acl_json"], {}),
            "reviewer": r["reviewer"],
            "decision_comment": r["decision_comment"],
            "result": _j(r["result_json"], None),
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
        if tenant_id is not None:
            with self.tenant_scoped_connection(
                tenant_id, owner_user_id or "", role or "viewer"
            ) as conn:
                r = conn.execute(
                    "SELECT * FROM tool_approval_checkpoints WHERE checkpoint_id = %s AND tenant_id = %s",
                    (checkpoint_id, tenant_id),
                ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
                r = conn.execute(
                    "SELECT * FROM tool_approval_checkpoints WHERE checkpoint_id = %s",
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
        return self._decode_checkpoint_row(r)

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
        """原子状态认领（pending -> executing/rejected），强制附带 tenant_id 条件纵深防跨租户更新。"""
        now = datetime.now(UTC).isoformat()
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, reviewer or "", role)
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
            if tenant_id is not None:
                row = conn.execute(
                    """
                    UPDATE tool_approval_checkpoints
                    SET status = %s,
                        reviewer = COALESCE(%s, reviewer),
                        decision_comment = COALESCE(%s, decision_comment),
                        result_json = COALESCE(%s::jsonb, result_json),
                        updated_at = %s
                    WHERE checkpoint_id = %s AND tenant_id = %s AND status = 'pending'
                    RETURNING checkpoint_id
                    """,
                    (
                        new_status,
                        reviewer,
                        decision_comment,
                        json.dumps(result, ensure_ascii=False) if result is not None else None,
                        now,
                        checkpoint_id,
                        tenant_id,
                    ),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    UPDATE tool_approval_checkpoints
                    SET status = %s,
                        reviewer = COALESCE(%s, reviewer),
                        decision_comment = COALESCE(%s, decision_comment),
                        result_json = COALESCE(%s::jsonb, result_json),
                        updated_at = %s
                    WHERE checkpoint_id = %s AND status = 'pending'
                    RETURNING checkpoint_id
                    """,
                    (
                        new_status,
                        reviewer,
                        decision_comment,
                        json.dumps(result, ensure_ascii=False) if result is not None else None,
                        now,
                        checkpoint_id,
                    ),
                ).fetchone()
        return row is not None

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
        now = datetime.now(UTC).isoformat()
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, reviewer or "", role)
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
            if tenant_id is not None:
                conn.execute(
                    """
                    UPDATE tool_approval_checkpoints
                    SET status = %s,
                        reviewer = COALESCE(%s, reviewer),
                        decision_comment = COALESCE(%s, decision_comment),
                        result_json = COALESCE(%s::jsonb, result_json),
                        updated_at = %s
                    WHERE checkpoint_id = %s AND tenant_id = %s
                    """,
                    (
                        status,
                        reviewer,
                        decision_comment,
                        json.dumps(result, ensure_ascii=False) if result is not None else None,
                        now,
                        checkpoint_id,
                        tenant_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE tool_approval_checkpoints
                    SET status = %s,
                        reviewer = COALESCE(%s, reviewer),
                        decision_comment = COALESCE(%s, decision_comment),
                        result_json = COALESCE(%s::jsonb, result_json),
                        updated_at = %s
                    WHERE checkpoint_id = %s
                    """,
                    (
                        status,
                        reviewer,
                        decision_comment,
                        json.dumps(result, ensure_ascii=False) if result is not None else None,
                        now,
                        checkpoint_id,
                    ),
                )
        return self.get_tool_checkpoint(
            checkpoint_id, tenant_id=tenant_id, owner_user_id=reviewer, role=role
        )

    def list_tool_checkpoints(
        self, limit: int = 50, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                rows = conn.execute(
                    "SELECT * FROM tool_approval_checkpoints WHERE tenant_id = %s ORDER BY updated_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
        else:
            with self._system_lookup_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM tool_approval_checkpoints ORDER BY updated_at DESC LIMIT %s",
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            item = self._decode_checkpoint_row(r)
            item.pop("loop_messages", None)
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
        from psycopg import errors as pg_errors

        try:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
                cur = conn.execute(
                    """
                    INSERT INTO runtime_mcp_servers (
                        server_id, name, url, transport, owner_scope, tenant_id, owner_user_id,
                        default_risk_level, encrypted_headers, enabled, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(server_id) DO UPDATE SET
                        name = EXCLUDED.name,
                        url = EXCLUDED.url,
                        default_risk_level = EXCLUDED.default_risk_level,
                        encrypted_headers = CASE WHEN EXCLUDED.encrypted_headers != ''
                                                 THEN EXCLUDED.encrypted_headers ELSE runtime_mcp_servers.encrypted_headers END,
                        enabled = EXCLUDED.enabled,
                        updated_at = EXCLUDED.updated_at
                    WHERE runtime_mcp_servers.tenant_id = EXCLUDED.tenant_id
                      AND runtime_mcp_servers.owner_user_id = EXCLUDED.owner_user_id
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
                        bool(enabled),
                        now,
                        now,
                    ),
                )
                if not cur.rowcount:
                    raise PermissionError(
                        f"Runtime MCP server '{server_id}' belongs to another owner or tenant."
                    )
        except (pg_errors.InsufficientPrivilege, pg_errors.UniqueViolation) as exc:
            raise PermissionError(
                f"Runtime MCP server '{server_id}' conflict or access denied."
            ) from exc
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
        if tenant_id is not None:
            with self.tenant_scoped_connection(
                tenant_id, user_id or "", "platform_admin" if user_id is None else "viewer"
            ) as conn:
                if user_id is not None:
                    r = conn.execute(
                        """
                        SELECT * FROM runtime_mcp_servers
                        WHERE server_id = %s AND tenant_id = %s
                          AND (owner_scope = 'tenant' OR owner_user_id = %s)
                        """,
                        (server_id, tenant_id, user_id),
                    ).fetchone()
                else:
                    r = conn.execute(
                        "SELECT * FROM runtime_mcp_servers WHERE server_id = %s AND tenant_id = %s",
                        (server_id, tenant_id),
                    ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
                r = conn.execute(
                    "SELECT * FROM runtime_mcp_servers WHERE server_id = %s",
                    (server_id,),
                ).fetchone()
        if not r:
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
        if not include_all_tenant and user_id is not None:
            with self.tenant_scoped_connection(tenant_id, user_id, "viewer") as conn:
                rows = conn.execute(
                    "SELECT * FROM runtime_mcp_servers WHERE tenant_id = %s AND (owner_scope = 'tenant' OR owner_user_id = %s) ORDER BY created_at DESC",
                    (tenant_id, user_id),
                ).fetchall()
        else:
            with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
                rows = conn.execute(
                    "SELECT * FROM runtime_mcp_servers WHERE tenant_id = %s ORDER BY created_at DESC",
                    (tenant_id,),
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
        with self.tenant_scoped_connection(
            tenant_id, owner_user_id or "", "platform_admin" if is_admin else "viewer"
        ) as conn:
            if is_admin:
                cur = conn.execute(
                    "DELETE FROM runtime_mcp_servers WHERE server_id = %s AND tenant_id = %s",
                    (server_id, tenant_id),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM runtime_mcp_servers WHERE server_id = %s AND tenant_id = %s AND owner_user_id = %s",
                    (server_id, tenant_id, owner_user_id or ""),
                )
            return bool(cur.rowcount and cur.rowcount > 0)

    # ==================== v7.0 动态模型供应商注册表（PG 16 FORCE RLS + AES-256-GCM 凭据加密） ====================

    @staticmethod
    def _decode_llm_provider_row(
        r: dict[str, Any], *, include_secret: bool = False
    ) -> dict[str, Any]:
        mj = r["models_json"]
        item: dict[str, Any] = {
            "provider_id": r["provider_id"],
            "tenant_id": r["tenant_id"],
            "name": r["name"],
            "provider_type": r["provider_type"],
            "base_url": r["base_url"],
            "has_api_key": bool(r["encrypted_api_key"]),
            "api_key_masked": r["api_key_masked"],
            "models": json.loads(mj) if isinstance(mj, str) else list(mj or []),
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
        from psycopg import errors as pg_errors

        try:
            with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
                if is_default:
                    conn.execute(
                        "UPDATE llm_providers SET is_default = FALSE WHERE tenant_id = %s AND provider_id != %s",
                        (tenant_id, provider_id),
                    )
                cur = conn.execute(
                    """
                    INSERT INTO llm_providers (
                        provider_id, tenant_id, name, provider_type, base_url,
                        encrypted_api_key, api_key_masked, models_json, default_model,
                        is_default, is_cloud, enabled, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(provider_id) DO UPDATE SET
                        name = EXCLUDED.name,
                        provider_type = EXCLUDED.provider_type,
                        base_url = EXCLUDED.base_url,
                        encrypted_api_key = CASE
                            WHEN %s THEN ''
                            WHEN EXCLUDED.encrypted_api_key != '' THEN EXCLUDED.encrypted_api_key
                            ELSE llm_providers.encrypted_api_key
                        END,
                        api_key_masked = CASE
                            WHEN %s THEN ''
                            WHEN EXCLUDED.encrypted_api_key != '' THEN EXCLUDED.api_key_masked
                            ELSE llm_providers.api_key_masked
                        END,
                        models_json = EXCLUDED.models_json,
                        default_model = EXCLUDED.default_model,
                        is_default = EXCLUDED.is_default,
                        is_cloud = EXCLUDED.is_cloud,
                        enabled = EXCLUDED.enabled,
                        updated_at = EXCLUDED.updated_at
                    WHERE llm_providers.tenant_id = EXCLUDED.tenant_id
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
                        bool(is_default),
                        bool(is_cloud),
                        bool(enabled),
                        now,
                        now,
                        bool(clear_api_key),
                        bool(clear_api_key),
                    ),
                )
                if not cur.rowcount:
                    raise PermissionError(
                        f"LLM provider '{provider_id}' belongs to another tenant."
                    )
        except (pg_errors.InsufficientPrivilege, pg_errors.UniqueViolation) as exc:
            raise PermissionError(
                f"LLM provider '{provider_id}' conflict or access denied."
            ) from exc
        return self.get_llm_provider(provider_id, tenant_id=tenant_id) or {"provider_id": provider_id}

    def get_llm_provider(
        self,
        provider_id: str,
        *,
        tenant_id: str | None = None,
        include_secret: bool = False,
    ) -> dict[str, Any] | None:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
                r = conn.execute(
                    "SELECT * FROM llm_providers WHERE provider_id = %s AND tenant_id = %s",
                    (provider_id, tenant_id),
                ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
                r = conn.execute(
                    "SELECT * FROM llm_providers WHERE provider_id = %s",
                    (provider_id,),
                ).fetchone()
        return self._decode_llm_provider_row(r, include_secret=include_secret) if r else None

    def list_llm_providers(
        self,
        *,
        tenant_id: str = "default",
        enabled_only: bool = False,
        include_secret: bool = False,
    ) -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            if enabled_only:
                rows = conn.execute(
                    "SELECT * FROM llm_providers WHERE tenant_id = %s AND enabled = TRUE ORDER BY is_default DESC, updated_at DESC",
                    (tenant_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM llm_providers WHERE tenant_id = %s ORDER BY is_default DESC, updated_at DESC",
                    (tenant_id,),
                ).fetchall()
        return [self._decode_llm_provider_row(r, include_secret=include_secret) for r in rows]

    def delete_llm_provider(
        self,
        provider_id: str,
        *,
        tenant_id: str = "default",
    ) -> bool:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                "DELETE FROM llm_providers WHERE provider_id = %s AND tenant_id = %s",
                (provider_id, tenant_id),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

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
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                """
                UPDATE llm_providers
                SET last_test_status = %s,
                    last_test_latency_ms = %s,
                    last_test_error = %s,
                    last_tested_at = %s,
                    updated_at = %s
                WHERE provider_id = %s AND tenant_id = %s
                """,
                (status[:32], latency_ms, error[:500], now, now, provider_id, tenant_id),
            )
            if not cur.rowcount:
                return None
        return self.get_llm_provider(provider_id, tenant_id=tenant_id)

    # ==================== v7.0 Phase 2 知识库集合/文档管理与 BYOD 离线日志包 (PG 16 FORCE RLS) ====================

    @staticmethod
    def _decode_kb_collection_row(r: dict[str, Any]) -> dict[str, Any]:
        depts = r["allowed_depts_json"]
        item = {
            "collection_id": r["collection_id"],
            "tenant_id": r["tenant_id"],
            "slug": r["slug"],
            "name": r["name"],
            "description": r["description"],
            "default_security_level": int(r["default_security_level"] or 0),
            "allowed_depts": json.loads(depts) if isinstance(depts, str) else list(depts or ["public"]),
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        if "document_count" in r:
            item["document_count"] = int(r["document_count"] or 0)
        if "total_chunks" in r:
            item["total_chunks"] = int(r["total_chunks"] or 0)
        return item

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
        with self.tenant_scoped_connection(tenant_id, created_by, "platform_admin") as conn:
            cur = conn.execute(
                """
                INSERT INTO kb_collections (
                    collection_id, tenant_id, slug, name, description,
                    default_security_level, allowed_depts_json, created_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                ON CONFLICT(collection_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    description = EXCLUDED.description,
                    default_security_level = EXCLUDED.default_security_level,
                    allowed_depts_json = EXCLUDED.allowed_depts_json,
                    updated_at = EXCLUDED.updated_at
                WHERE kb_collections.tenant_id = EXCLUDED.tenant_id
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
            if not cur.rowcount:
                raise PermissionError(f"Collection '{collection_id}' belongs to another tenant.")
        return self.get_kb_collection(collection_id, tenant_id=tenant_id) or {
            "collection_id": collection_id
        }

    def get_kb_collection(
        self, collection_id: str, *, tenant_id: str | None = None
    ) -> dict[str, Any] | None:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
                r = conn.execute(
                    """
                    SELECT c.*,
                           (SELECT COUNT(*) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS document_count,
                           (SELECT COALESCE(SUM(d.chunk_count), 0) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS total_chunks
                    FROM kb_collections c
                    WHERE c.collection_id = %s AND c.tenant_id = %s
                    """,
                    (collection_id, tenant_id),
                ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
                r = conn.execute(
                    "SELECT * FROM kb_collections WHERE collection_id = %s", (collection_id,)
                ).fetchone()
        return self._decode_kb_collection_row(r) if r else None

    def get_kb_collection_by_slug(
        self, slug: str, *, tenant_id: str = "default"
    ) -> dict[str, Any] | None:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            r = conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS document_count,
                       (SELECT COALESCE(SUM(d.chunk_count), 0) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS total_chunks
                FROM kb_collections c
                WHERE c.tenant_id = %s AND c.slug = %s
                """,
                (tenant_id, slug),
            ).fetchone()
        return self._decode_kb_collection_row(r) if r else None

    def list_kb_collections(self, *, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            rows = conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS document_count,
                       (SELECT COALESCE(SUM(d.chunk_count), 0) FROM kb_documents d WHERE d.collection_id = c.collection_id AND d.tenant_id = c.tenant_id) AS total_chunks
                FROM kb_collections c
                WHERE c.tenant_id = %s
                ORDER BY c.updated_at DESC
                """,
                (tenant_id,),
            ).fetchall()
        return [self._decode_kb_collection_row(r) for r in rows]

    def delete_kb_collection(self, collection_id: str, *, tenant_id: str = "default") -> bool:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            conn.execute(
                "DELETE FROM kb_documents WHERE collection_id = %s AND tenant_id = %s",
                (collection_id, tenant_id),
            )
            cur = conn.execute(
                "DELETE FROM kb_collections WHERE collection_id = %s AND tenant_id = %s",
                (collection_id, tenant_id),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    @staticmethod
    def _decode_kb_document_row(
        r: dict[str, Any], *, include_storage_path: bool = False
    ) -> dict[str, Any]:
        depts = r["allowed_depts_json"]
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
            "allowed_depts": json.loads(depts) if isinstance(depts, str) else list(depts or ["public"]),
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
        with self.tenant_scoped_connection(tenant_id, uploaded_by, "platform_admin") as conn:
            cur = conn.execute(
                """
                INSERT INTO kb_documents (
                    doc_id, tenant_id, collection_id, filename, logical_source_file,
                    content_type, byte_size, sha256, security_level, allowed_depts_json,
                    status, chunk_count, index_mode, error_message, storage_path,
                    uploaded_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(doc_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    chunk_count = EXCLUDED.chunk_count,
                    index_mode = EXCLUDED.index_mode,
                    error_message = EXCLUDED.error_message,
                    security_level = EXCLUDED.security_level,
                    allowed_depts_json = EXCLUDED.allowed_depts_json,
                    updated_at = EXCLUDED.updated_at
                WHERE kb_documents.tenant_id = EXCLUDED.tenant_id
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
            if not cur.rowcount:
                raise PermissionError(f"KB document '{doc_id}' belongs to another tenant.")
        return self.get_kb_document(doc_id, tenant_id=tenant_id) or {"doc_id": doc_id}

    def get_kb_document(
        self,
        doc_id: str,
        *,
        tenant_id: str | None = None,
        include_storage_path: bool = False,
    ) -> dict[str, Any] | None:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
                r = conn.execute(
                    "SELECT * FROM kb_documents WHERE doc_id = %s AND tenant_id = %s",
                    (doc_id, tenant_id),
                ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
                r = conn.execute("SELECT * FROM kb_documents WHERE doc_id = %s", (doc_id,)).fetchone()
        return (
            self._decode_kb_document_row(r, include_storage_path=include_storage_path) if r else None
        )

    def list_kb_documents(
        self,
        *,
        tenant_id: str = "default",
        collection_id: str | None = None,
        limit: int = 200,
        include_storage_path: bool = False,
    ) -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            if collection_id:
                rows = conn.execute(
                    "SELECT * FROM kb_documents WHERE tenant_id = %s AND collection_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, collection_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM kb_documents WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
        return [
            self._decode_kb_document_row(r, include_storage_path=include_storage_path) for r in rows
        ]

    def delete_kb_document(self, doc_id: str, *, tenant_id: str = "default") -> bool:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                "DELETE FROM kb_documents WHERE doc_id = %s AND tenant_id = %s",
                (doc_id, tenant_id),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    @staticmethod
    def _decode_log_bundle_row(
        r: dict[str, Any], *, include_storage_path: bool = False
    ) -> dict[str, Any]:
        sj = r["last_summary_json"]
        item: dict[str, Any] = {
            "bundle_id": r["bundle_id"],
            "tenant_id": r["tenant_id"],
            "owner_user_id": r["owner_user_id"],
            "name": r["name"],
            "source_filename": r["source_filename"],
            "file_count": int(r["file_count"] or 0),
            "total_bytes": int(r["total_bytes"] or 0),
            "last_health_status": r["last_health_status"],
            "last_summary": json.loads(sj) if isinstance(sj, str) else dict(sj or {}),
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
            cur = conn.execute(
                """
                INSERT INTO user_log_bundles (
                    bundle_id, tenant_id, owner_user_id, name, source_filename,
                    file_count, total_bytes, storage_dir, last_health_status,
                    last_summary_json, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT(bundle_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    last_health_status = EXCLUDED.last_health_status,
                    last_summary_json = EXCLUDED.last_summary_json,
                    updated_at = EXCLUDED.updated_at
                WHERE user_log_bundles.tenant_id = EXCLUDED.tenant_id
                  AND user_log_bundles.owner_user_id = EXCLUDED.owner_user_id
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
            if not cur.rowcount:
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id or "", role) as conn:
            r = conn.execute(
                "SELECT * FROM user_log_bundles WHERE bundle_id = %s AND tenant_id = %s",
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
        return self._decode_log_bundle_row(r, include_storage_path=include_storage_path)

    def list_user_log_bundles(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        role: str = "viewer",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, owner_user_id, role) as conn:
            if role == "platform_admin":
                rows = conn.execute(
                    "SELECT * FROM user_log_bundles WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM user_log_bundles WHERE tenant_id = %s AND owner_user_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, owner_user_id, limit),
                ).fetchall()
        return [self._decode_log_bundle_row(r, include_storage_path=False) for r in rows]

    def delete_user_log_bundle(
        self,
        bundle_id: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        role: str = "viewer",
    ) -> bool:
        with self.tenant_scoped_connection(tenant_id, owner_user_id, role) as conn:
            if role == "platform_admin":
                cur = conn.execute(
                    "DELETE FROM user_log_bundles WHERE bundle_id = %s AND tenant_id = %s",
                    (bundle_id, tenant_id),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM user_log_bundles WHERE bundle_id = %s AND tenant_id = %s AND owner_user_id = %s",
                    (bundle_id, tenant_id, owner_user_id),
                )
            return bool(cur.rowcount and cur.rowcount > 0)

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
        with self.tenant_scoped_connection(tenant_id, user_id, "viewer") as conn:
            conn.execute(
                """
                INSERT INTO message_feedback (
                    feedback_id, tenant_id, user_id, session_id, message_id,
                    rating, reason, model_name, plugins_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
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
        return {"feedback_id": fid, "rating": clamped, "created_at": now}

    def get_feedback_summary(self, tenant_id: str | None = None) -> dict[str, Any]:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                rows = conn.execute(
                    "SELECT rating FROM message_feedback WHERE tenant_id = %s",
                    (tenant_id,),
                ).fetchall()
        else:
            with self._system_lookup_connection() as conn:
                rows = conn.execute("SELECT rating FROM message_feedback").fetchall()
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
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                rows = conn.execute(
                    "SELECT * FROM message_feedback WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
        else:
            with self._system_lookup_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM message_feedback ORDER BY created_at DESC LIMIT %s",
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
                "plugins": json.loads(r["plugins_json"] or "[]")
                if isinstance(r["plugins_json"], str)
                else list(r["plugins_json"] or []),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def get_ops_overview_stats(self, *, tenant_id: str | None = None) -> dict[str, Any]:
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, "", "platform_admin")
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
            if tenant_id is not None:
                tr_agg = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_req,
                        COALESCE(SUM(CASE WHEN cache_hit THEN 1 ELSE 0 END), 0) AS cache_hits,
                        COALESCE(SUM(CASE WHEN verified IS NOT NULL THEN 1 ELSE 0 END), 0) AS ver_total,
                        COALESCE(SUM(CASE WHEN verified = TRUE THEN 1 ELSE 0 END), 0) AS ver_pass,
                        COALESCE(AVG(latency_ms), 0.0) AS avg_ms,
                        COALESCE(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms), 0.0) AS p95_ms,
                        COALESCE(SUM(total_tokens), 0) AS tok_sum
                    FROM request_traces
                    WHERE tenant_id = %s
                    """,
                    (tenant_id,),
                ).fetchone()
                approvals = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM approval_tickets WHERE tenant_id = %s GROUP BY status",
                    (tenant_id,),
                ).fetchall()
                tool_ckpts = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM tool_approval_checkpoints WHERE tenant_id = %s GROUP BY status",
                    (tenant_id,),
                ).fetchall()
                sess_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM chat_sessions WHERE tenant_id = %s",
                    (tenant_id,),
                ).fetchone()
                users_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = %s AND is_active = TRUE",
                    (tenant_id,),
                ).fetchone()
                mcp_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM runtime_mcp_servers WHERE tenant_id = %s AND enabled = TRUE",
                    (tenant_id,),
                ).fetchone()
            else:
                tr_agg = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_req,
                        COALESCE(SUM(CASE WHEN cache_hit THEN 1 ELSE 0 END), 0) AS cache_hits,
                        COALESCE(SUM(CASE WHEN verified IS NOT NULL THEN 1 ELSE 0 END), 0) AS ver_total,
                        COALESCE(SUM(CASE WHEN verified = TRUE THEN 1 ELSE 0 END), 0) AS ver_pass,
                        COALESCE(AVG(latency_ms), 0.0) AS avg_ms,
                        COALESCE(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms), 0.0) AS p95_ms,
                        COALESCE(SUM(total_tokens), 0) AS tok_sum
                    FROM request_traces
                    """
                ).fetchone()
                approvals = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM approval_tickets GROUP BY status"
                ).fetchall()
                tool_ckpts = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM tool_approval_checkpoints GROUP BY status"
                ).fetchall()
                sess_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM chat_sessions").fetchone()
                users_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE is_active = TRUE"
                ).fetchone()
                mcp_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM runtime_mcp_servers WHERE enabled = TRUE"
                ).fetchone()
            if tenant_id is not None:
                incidents = conn.execute(
                    "SELECT COUNT(*) AS cnt, AVG(noise_reduction_pct) AS avg_nr, SUM(raw_event_count) AS raw_sum FROM incident_records WHERE tenant_id = %s",
                    (tenant_id,),
                ).fetchone()
                ingests = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM ingest_jobs WHERE tenant_id = %s GROUP BY status",
                    (tenant_id,),
                ).fetchall()
            else:
                incidents = conn.execute(
                    "SELECT COUNT(*) AS cnt, AVG(noise_reduction_pct) AS avg_nr, SUM(raw_event_count) AS raw_sum FROM incident_records"
                ).fetchone()
                ingests = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM ingest_jobs GROUP BY status"
                ).fetchall()

        total_req = int(tr_agg["total_req"] or 0) if tr_agg else 0
        cache_hits = int(tr_agg["cache_hits"] or 0) if tr_agg else 0
        ver_total = int(tr_agg["ver_total"] or 0) if tr_agg else 0
        ver_pass = int(tr_agg["ver_pass"] or 0) if tr_agg else 0
        avg_ms = round(float(tr_agg["avg_ms"] or 0.0), 2) if tr_agg else 0.0
        p95_ms = round(float(tr_agg["p95_ms"] or 0.0), 2) if tr_agg else 0.0
        tok_sum = int(tr_agg["tok_sum"] or 0) if tr_agg else 0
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
            "pg_rls_enabled": bool(getattr(self, "rls_enabled", False)),
        }

    def get_ops_timeseries(
        self,
        *,
        tenant_id: str | None = None,
        window_hours: int = 24,
        bucket: str = "hour",
    ) -> dict[str, Any]:
        """按小时/按天聚合 PG 16 真实运行时序指标（严格受 tenant_scoped_connection RLS 隔离）。"""
        eff_hours = max(1, min(int(window_hours), 24 * 90))
        now_utc = datetime.now(UTC)
        cutoff_iso = (now_utc - timedelta(hours=eff_hours + 24)).isoformat()
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, "", "platform_admin")
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
            if tenant_id is not None:
                tr_rows = conn.execute(
                    """
                    SELECT created_at, endpoint, provider, model, cache_hit, verified, latency_ms, total_tokens
                    FROM request_traces
                    WHERE tenant_id = %s AND created_at >= %s
                    ORDER BY created_at ASC
                    LIMIT 20000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                ckpt_rows = conn.execute(
                    """
                    SELECT status, created_at FROM tool_approval_checkpoints
                    WHERE tenant_id = %s AND (created_at >= %s OR status = 'pending')
                    LIMIT 5000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                appr_rows = conn.execute(
                    """
                    SELECT status, created_at FROM approval_tickets
                    WHERE tenant_id = %s AND (created_at >= %s OR status = 'pending')
                    LIMIT 5000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                ev_rows = conn.execute(
                    """
                    SELECT event_type, payload_json, created_at FROM session_events
                    WHERE tenant_id = %s AND created_at >= %s
                    LIMIT 20000
                    """,
                    (tenant_id, cutoff_iso),
                ).fetchall()
                ing_rows = conn.execute(
                    "SELECT status FROM ingest_jobs WHERE tenant_id = %s",
                    (tenant_id,),
                ).fetchall()
            else:
                tr_rows = conn.execute(
                    """
                    SELECT created_at, endpoint, provider, model, cache_hit, verified, latency_ms, total_tokens
                    FROM request_traces
                    WHERE created_at >= %s
                    ORDER BY created_at ASC
                    LIMIT 20000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                ckpt_rows = conn.execute(
                    """
                    SELECT status, created_at FROM tool_approval_checkpoints
                    WHERE created_at >= %s OR status = 'pending'
                    LIMIT 5000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                appr_rows = conn.execute(
                    """
                    SELECT status, created_at FROM approval_tickets
                    WHERE created_at >= %s OR status = 'pending'
                    LIMIT 5000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                ev_rows = conn.execute(
                    """
                    SELECT event_type, payload_json, created_at FROM session_events
                    WHERE created_at >= %s
                    LIMIT 20000
                    """,
                    (cutoff_iso,),
                ).fetchall()
                ing_rows = conn.execute("SELECT status FROM ingest_jobs").fetchall()

        traces = [dict(r) for r in tr_rows]
        approvals = [dict(r) for r in ckpt_rows] + [dict(r) for r in appr_rows]
        session_events = [
            {
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"] or "{}")
                if isinstance(r["payload_json"], str)
                else dict(r["payload_json"] or {}),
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
    def _decode_project_row(r: dict[str, Any]) -> dict[str, Any]:
        kb_raw = r.get("kb_collection_ids_json")
        plg_raw = r.get("default_plugins_json")
        d: dict[str, Any] = {
            "project_id": r["project_id"],
            "tenant_id": r["tenant_id"],
            "slug": r["slug"],
            "name": r["name"],
            "description": r["description"],
            "repo_path": r["repo_path"],
            "repo_git_url": r["repo_git_url"],
            "kb_collection_ids": json.loads(kb_raw)
            if isinstance(kb_raw, str)
            else list(kb_raw or []),
            "default_plugins": json.loads(plg_raw)
            if isinstance(plg_raw, str)
            else list(plg_raw or []),
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        if "register_count" in r:
            d["register_count"] = int(r["register_count"] or 0)
        if "ticket_count" in r:
            d["ticket_count"] = int(r["ticket_count"] or 0)
        if "connection_count" in r:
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
        with self.tenant_scoped_connection(tenant_id, created_by, "platform_admin") as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    project_id, tenant_id, slug, name, description, repo_path, repo_git_url,
                    kb_collection_ids_json, default_plugins_json, created_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    description = EXCLUDED.description,
                    repo_path = EXCLUDED.repo_path,
                    repo_git_url = EXCLUDED.repo_git_url,
                    kb_collection_ids_json = EXCLUDED.kb_collection_ids_json,
                    default_plugins_json = EXCLUDED.default_plugins_json,
                    updated_at = EXCLUDED.updated_at
                WHERE projects.tenant_id = EXCLUDED.tenant_id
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
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            row = conn.execute(
                """
                SELECT p.*,
                       (SELECT COUNT(*) FROM project_register_defs r
                        WHERE r.project_id = p.project_id AND r.tenant_id = p.tenant_id) AS register_count,
                       (SELECT COUNT(*) FROM project_tickets t
                        WHERE t.project_id = p.project_id AND t.tenant_id = p.tenant_id) AS ticket_count,
                       (SELECT COUNT(*) FROM southbound_connections c
                        WHERE c.project_id = p.project_id AND c.tenant_id = p.tenant_id) AS connection_count
                FROM projects p
                WHERE p.project_id = %s AND p.tenant_id = %s
                """,
                (project_id, tenant_id),
            ).fetchone()
        return self._decode_project_row(row) if row else None

    def get_project_by_slug(self, slug: str, *, tenant_id: str = "default") -> dict[str, Any] | None:
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE slug = %s AND tenant_id = %s",
                (slug, tenant_id),
            ).fetchone()
        return self._decode_project_row(row) if row else None

    def list_projects(self, *, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            rows = conn.execute(
                """
                SELECT p.*,
                       (SELECT COUNT(*) FROM project_register_defs r
                        WHERE r.project_id = p.project_id AND r.tenant_id = p.tenant_id) AS register_count,
                       (SELECT COUNT(*) FROM project_tickets t
                        WHERE t.project_id = p.project_id AND t.tenant_id = p.tenant_id) AS ticket_count,
                       (SELECT COUNT(*) FROM southbound_connections c
                        WHERE c.project_id = p.project_id AND c.tenant_id = p.tenant_id) AS connection_count
                FROM projects p
                WHERE p.tenant_id = %s
                ORDER BY p.updated_at DESC
                """,
                (tenant_id,),
            ).fetchall()
        return [self._decode_project_row(r) for r in rows]

    def delete_project(self, project_id: str, *, tenant_id: str = "default") -> bool:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            conn.execute(
                "DELETE FROM project_register_defs WHERE project_id = %s AND tenant_id = %s",
                (project_id, tenant_id),
            )
            conn.execute(
                "DELETE FROM project_tickets WHERE project_id = %s AND tenant_id = %s",
                (project_id, tenant_id),
            )
            conn.execute(
                "DELETE FROM southbound_connections WHERE project_id = %s AND tenant_id = %s",
                (project_id, tenant_id),
            )
            cur = conn.execute(
                "DELETE FROM projects WHERE project_id = %s AND tenant_id = %s",
                (project_id, tenant_id),
            )
            return bool(cur.rowcount)

    @staticmethod
    def _decode_register_def_row(r: dict[str, Any]) -> dict[str, Any]:
        fields_raw = r.get("fields_json")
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
            "fields": json.loads(fields_raw)
            if isinstance(fields_raw, str)
            else list(fields_raw or []),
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
        with self.tenant_scoped_connection(tenant_id, created_by, "platform_admin") as conn:
            conn.execute(
                """
                INSERT INTO project_register_defs (
                    reg_def_id, tenant_id, project_id, schema_id, device_name, register_name,
                    address, bit_width, read_only, source_format, source_filename, datasheet_ref,
                    fields_json, created_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                ON CONFLICT(tenant_id, project_id, schema_id) DO UPDATE SET
                    device_name = EXCLUDED.device_name,
                    register_name = EXCLUDED.register_name,
                    address = EXCLUDED.address,
                    bit_width = EXCLUDED.bit_width,
                    read_only = EXCLUDED.read_only,
                    source_format = EXCLUDED.source_format,
                    source_filename = EXCLUDED.source_filename,
                    datasheet_ref = EXCLUDED.datasheet_ref,
                    fields_json = EXCLUDED.fields_json,
                    updated_at = EXCLUDED.updated_at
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
                    bool(read_only),
                    source_format[:16],
                    source_filename[:255],
                    datasheet_ref[:255],
                    fields_json,
                    created_by,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM project_register_defs WHERE tenant_id = %s AND project_id = %s AND schema_id = %s",
                (tenant_id, project_id, schema_id),
            ).fetchone()
        return (
            self._decode_register_def_row(row)
            if row
            else {"reg_def_id": reg_def_id, "schema_id": schema_id}
        )

    def list_project_register_defs(
        self, *, tenant_id: str = "default", project_id: str
    ) -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            rows = conn.execute(
                """
                SELECT * FROM project_register_defs
                WHERE tenant_id = %s AND project_id = %s
                ORDER BY device_name ASC, address ASC, schema_id ASC
                """,
                (tenant_id, project_id),
            ).fetchall()
        return [self._decode_register_def_row(r) for r in rows]

    def delete_project_register_def(
        self, reg_def_id: str, *, tenant_id: str = "default", project_id: str
    ) -> bool:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                "DELETE FROM project_register_defs WHERE reg_def_id = %s AND tenant_id = %s AND project_id = %s",
                (reg_def_id, tenant_id, project_id),
            )
            return bool(cur.rowcount)

    @staticmethod
    def _decode_ticket_row(r: dict[str, Any]) -> dict[str, Any]:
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
        with self.tenant_scoped_connection(tenant_id, created_by, "platform_admin") as conn:
            conn.execute(
                """
                INSERT INTO project_tickets (
                    ticket_id, tenant_id, project_id, title, symptom, target_module, upstream_module,
                    reported_version, log_bundle_id, severity, status, source, created_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(ticket_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    symptom = EXCLUDED.symptom,
                    target_module = EXCLUDED.target_module,
                    upstream_module = EXCLUDED.upstream_module,
                    reported_version = EXCLUDED.reported_version,
                    log_bundle_id = EXCLUDED.log_bundle_id,
                    severity = EXCLUDED.severity,
                    status = EXCLUDED.status,
                    updated_at = EXCLUDED.updated_at
                WHERE project_tickets.tenant_id = EXCLUDED.tenant_id
                  AND project_tickets.project_id = EXCLUDED.project_id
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
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            if project_id:
                row = conn.execute(
                    "SELECT * FROM project_tickets WHERE ticket_id = %s AND tenant_id = %s AND project_id = %s",
                    (ticket_id, tenant_id, project_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM project_tickets WHERE ticket_id = %s AND tenant_id = %s",
                    (ticket_id, tenant_id),
                ).fetchone()
        return self._decode_ticket_row(row) if row else None

    def list_project_tickets(
        self, *, tenant_id: str = "default", project_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            if project_id:
                rows = conn.execute(
                    """
                    SELECT * FROM project_tickets
                    WHERE tenant_id = %s AND project_id = %s
                    ORDER BY updated_at DESC
                    LIMIT %s
                    """,
                    (tenant_id, project_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM project_tickets
                    WHERE tenant_id = %s
                    ORDER BY updated_at DESC
                    LIMIT %s
                    """,
                    (tenant_id, limit),
                ).fetchall()
        return [self._decode_ticket_row(r) for r in rows]

    def delete_project_ticket(
        self, ticket_id: str, *, tenant_id: str = "default", project_id: str
    ) -> bool:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                "DELETE FROM project_tickets WHERE ticket_id = %s AND tenant_id = %s AND project_id = %s",
                (ticket_id, tenant_id, project_id),
            )
            return bool(cur.rowcount)

    @staticmethod
    def _decode_southbound_conn_row(
        r: dict[str, Any], *, include_secret: bool = False
    ) -> dict[str, Any]:
        wl_raw = r.get("readonly_whitelist_json")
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
            "readonly_whitelist": json.loads(wl_raw)
            if isinstance(wl_raw, str)
            else list(wl_raw or []),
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
        with self.tenant_scoped_connection(tenant_id, created_by, "platform_admin") as conn:
            existing = conn.execute(
                "SELECT secret_encrypted, secret_masked FROM southbound_connections WHERE connection_id = %s AND tenant_id = %s",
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
            conn.execute(
                """
                INSERT INTO southbound_connections (
                    connection_id, tenant_id, project_id, name, driver_type, host, port, username,
                    auth_kind, secret_encrypted, secret_masked, readonly_whitelist_json,
                    max_sessions, timeout_sec, enabled, created_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(connection_id) DO UPDATE SET
                    project_id = EXCLUDED.project_id,
                    name = EXCLUDED.name,
                    driver_type = EXCLUDED.driver_type,
                    host = EXCLUDED.host,
                    port = EXCLUDED.port,
                    username = EXCLUDED.username,
                    auth_kind = EXCLUDED.auth_kind,
                    secret_encrypted = EXCLUDED.secret_encrypted,
                    secret_masked = EXCLUDED.secret_masked,
                    readonly_whitelist_json = EXCLUDED.readonly_whitelist_json,
                    max_sessions = EXCLUDED.max_sessions,
                    timeout_sec = EXCLUDED.timeout_sec,
                    enabled = EXCLUDED.enabled,
                    updated_at = EXCLUDED.updated_at
                WHERE southbound_connections.tenant_id = EXCLUDED.tenant_id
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
                    bool(enabled),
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
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            row = conn.execute(
                "SELECT * FROM southbound_connections WHERE connection_id = %s AND tenant_id = %s",
                (connection_id, tenant_id),
            ).fetchone()
        return self._decode_southbound_conn_row(row, include_secret=include_secret) if row else None

    def list_southbound_connections(
        self,
        *,
        tenant_id: str = "default",
        project_id: str | None = None,
        include_secret: bool = False,
    ) -> list[dict[str, Any]]:
        with self.tenant_scoped_connection(tenant_id, "", "viewer") as conn:
            if project_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM southbound_connections
                    WHERE tenant_id = %s AND (project_id = %s OR project_id = '')
                    ORDER BY updated_at DESC
                    """,
                    (tenant_id, project_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM southbound_connections
                    WHERE tenant_id = %s
                    ORDER BY updated_at DESC
                    """,
                    (tenant_id,),
                ).fetchall()
        return [self._decode_southbound_conn_row(r, include_secret=include_secret) for r in rows]

    def delete_southbound_connection(
        self, connection_id: str, *, tenant_id: str = "default"
    ) -> bool:
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                "DELETE FROM southbound_connections WHERE connection_id = %s AND tenant_id = %s",
                (connection_id, tenant_id),
            )
            return bool(cur.rowcount)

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
        with self.tenant_scoped_connection(tenant_id, "", "platform_admin") as conn:
            cur = conn.execute(
                """
                UPDATE southbound_connections
                SET last_health_status = %s, last_health_latency_ms = %s, last_health_error = %s,
                    last_checked_at = %s, updated_at = %s
                WHERE connection_id = %s AND tenant_id = %s
                """,
                (status[:32], latency_ms, error[:500], now, now, connection_id, tenant_id),
            )
            if not cur.rowcount:
                return None
        return self.get_southbound_connection(connection_id, tenant_id=tenant_id)
