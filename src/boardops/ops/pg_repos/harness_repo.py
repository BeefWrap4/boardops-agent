"""PostgreSQL 16 跨会话长期记忆、工具审批检查点、外部 MCP、反馈与全局统计子仓储。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any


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
