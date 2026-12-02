"""PostgreSQL 16 分布式存储与 LangGraph PostgresSaver Checkpointer 工厂。

职责：
1. 承接多实例无状态 API 的共享状态：Trace 审计、会话记忆、人工审批工单、高危写操作幂等表、
   Outbox 事务发件箱、实时告警事故表；
2. 提供官方 `langgraph.checkpoint.postgres.PostgresSaver` 持久化 Checkpointer，使 LangGraph
   `interrupt()` 挂起状态在容器重启或跨副本调度后仍能零丢状态恢复执行。
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from boardops.config import Settings, get_settings
from boardops.ops.trace_store import MemoryTurn, TraceAndMemoryStore, TraceRecord

logger = logging.getLogger(__name__)


class PostgresTraceStore:
    """基于 psycopg3 ConnectionPool 的 PostgreSQL 16 分布式业务存储（与 SQLite 接口完全兼容）。"""

    def __init__(self, dsn: str, *, max_pool_size: int = 10, require_rls: bool = False) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        self.dsn = dsn
        self._require_rls = require_rls
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=max_pool_size,
            kwargs={"autocommit": True, "row_factory": dict_row},
            open=True,
        )
        self._init_tables()

    def _init_tables(self) -> None:
        ddl_statements = [
            """
            CREATE TABLE IF NOT EXISTS request_traces (
                trace_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                cache_hit BOOLEAN NOT NULL DEFAULT FALSE,
                verified BOOLEAN,
                retry_count INTEGER NOT NULL DEFAULT 0,
                latency_ms DOUBLE PRECISION NOT NULL,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                input_summary TEXT NOT NULL,
                output_summary TEXT NOT NULL,
                detail_json JSONB NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_traces_created ON request_traces(created_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS conversation_turns (
                id BIGSERIAL PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_turns_session ON conversation_turns(session_id, id)",
            """
            CREATE TABLE IF NOT EXISTS approval_tickets (
                thread_id TEXT PRIMARY KEY,
                scenario_id TEXT NOT NULL,
                action_name TEXT NOT NULL,
                target_device TEXT NOT NULL,
                status TEXT NOT NULL,
                approver TEXT,
                approval_token TEXT,
                payload_json JSONB NOT NULL,
                result_json JSONB,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS action_idempotency_keys (
                idempotency_key TEXT PRIMARY KEY,
                action_name TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                target_device TEXT NOT NULL,
                result_json JSONB NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ingest_jobs (
                job_id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                file_path TEXT NOT NULL,
                doc_type TEXT,
                security_level INTEGER NOT NULL DEFAULT 1,
                allowed_depts_json JSONB NOT NULL,
                status TEXT NOT NULL,
                retry_count INTEGER NOT NULL DEFAULT 0,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS outbox_events (
                id BIGSERIAL PRIMARY KEY,
                event_id TEXT UNIQUE NOT NULL,
                topic TEXT NOT NULL,
                partition_key TEXT NOT NULL,
                payload_json JSONB NOT NULL,
                published BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TEXT NOT NULL,
                published_at TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_outbox_unpub ON outbox_events(published, id)",
            """
            CREATE TABLE IF NOT EXISTS incident_records (
                incident_id TEXT PRIMARY KEY,
                board_id TEXT NOT NULL,
                primary_device TEXT NOT NULL,
                primary_alarm_code TEXT NOT NULL,
                raw_event_count INTEGER NOT NULL,
                unique_cluster_count INTEGER NOT NULL,
                noise_reduction_pct DOUBLE PRECISION NOT NULL,
                status TEXT NOT NULL,
                diagnosis_json JSONB NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_incidents_created ON incident_records(created_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS chat_sessions (
                session_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL DEFAULT 'u_oncall',
                title TEXT NOT NULL,
                enabled_plugins_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                model_provider TEXT NOT NULL DEFAULT 'local',
                model_name TEXT NOT NULL DEFAULT '',
                acl_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                summary_text TEXT NOT NULL DEFAULT '',
                message_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'",
            "ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT 'u_oncall'",
            "CREATE INDEX IF NOT EXISTS idx_pg_chat_sessions_updated ON chat_sessions(updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_pg_chat_sessions_owner ON chat_sessions(tenant_id, owner_user_id, updated_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id BIGSERIAL PRIMARY KEY,
                session_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL DEFAULT 'u_oncall',
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                blocks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                meta_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TEXT NOT NULL
            )
            """,
            "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'",
            "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT 'u_oncall'",
            "CREATE INDEX IF NOT EXISTS idx_pg_chat_messages_session ON chat_messages(session_id, id)",
            """
            CREATE TABLE IF NOT EXISTS tenants (
                tenant_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                quota_rpm INTEGER NOT NULL DEFAULT 120,
                quota_daily_tokens INTEGER NOT NULL DEFAULT 500000,
                allowed_models_json JSONB NOT NULL DEFAULT '["*"]'::jsonb,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'viewer',
                dept TEXT NOT NULL DEFAULT 'general',
                security_clearance INTEGER NOT NULL DEFAULT 0,
                quota_daily_tokens INTEGER,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TEXT NOT NULL,
                last_login_at TEXT NOT NULL DEFAULT ''
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_users_tenant ON users(tenant_id, username)",
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                key_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT UNIQUE NOT NULL,
                scopes_json JSONB NOT NULL DEFAULT '["chat","rag","tools:read"]'::jsonb,
                expires_at TEXT NOT NULL DEFAULT '',
                revoked_at TEXT NOT NULL DEFAULT '',
                last_used_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_api_keys_user ON api_keys(tenant_id, user_id)",
            """
            CREATE TABLE IF NOT EXISTS iam_audit_logs (
                audit_id TEXT PRIMARY KEY,
                actor_user_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                action TEXT NOT NULL,
                target_id TEXT NOT NULL,
                detail_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_iam_audit_created ON iam_audit_logs(created_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS user_memories (
                memory_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL,
                content TEXT NOT NULL,
                tags_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                source_session_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_user_memories_owner ON user_memories(tenant_id, owner_user_id, created_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS tool_approval_checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                plugin TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                arguments_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                risk_level TEXT NOT NULL DEFAULT 'write',
                tainted BOOLEAN NOT NULL DEFAULT FALSE,
                idempotency_key TEXT NOT NULL,
                loop_messages_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                pending_call_id TEXT NOT NULL DEFAULT '',
                acl_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                reviewer TEXT NOT NULL DEFAULT '',
                decision_comment TEXT NOT NULL DEFAULT '',
                result_json JSONB,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_tool_ckpts_owner ON tool_approval_checkpoints(tenant_id, owner_user_id, updated_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS runtime_mcp_servers (
                server_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                transport TEXT NOT NULL DEFAULT 'streamable-http',
                owner_scope TEXT NOT NULL DEFAULT 'user',
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL,
                default_risk_level TEXT NOT NULL DEFAULT 'read',
                encrypted_headers TEXT NOT NULL DEFAULT '',
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_runtime_mcp_owner ON runtime_mcp_servers(tenant_id, owner_user_id)",
            """
            CREATE TABLE IF NOT EXISTS message_feedback (
                feedback_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                rating INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                model_name TEXT NOT NULL DEFAULT '',
                plugins_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_msg_feedback_created ON message_feedback(created_at DESC)",
        ]
        with self._pool.connection() as conn:
            for stmt in ddl_statements:
                conn.execute(stmt)
            # 历史表兼容迁移：补齐多租户隔离列
            for tbl, col, col_def in (
                ("request_traces", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("conversation_turns", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("conversation_turns", "owner_user_id", "TEXT NOT NULL DEFAULT 'u_oncall'"),
                ("approval_tickets", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("incident_records", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
            ):
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {col_def}")
        self._init_rls_policies()

    def _init_rls_policies(self) -> None:
        """为多用户租户表启用 PostgreSQL 16 原生 Row-Level Security (RLS) 内核级兜底隔离。"""
        rls_stmts = [
            """
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'boardops_app') THEN
                    CREATE ROLE boardops_app NOSUPERUSER NOBYPASSRLS NOLOGIN;
                END IF;
            END $$;
            """,
            "GRANT USAGE ON SCHEMA public TO boardops_app",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO boardops_app",
            "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO boardops_app",
        ]
        owner_tables = (
            ("chat_sessions", "owner_user_id"),
            ("chat_messages", "owner_user_id"),
            ("user_memories", "owner_user_id"),
            ("tool_approval_checkpoints", "owner_user_id"),
            ("api_keys", "user_id"),
            ("message_feedback", "user_id"),
        )
        for tbl, col in owner_tables:
            rls_stmts.extend(
                [
                    f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY",
                    f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY",
                    f"DROP POLICY IF EXISTS tenant_user_isolation ON {tbl}",
                    f"""
                    CREATE POLICY tenant_user_isolation ON {tbl}
                    USING (
                        tenant_id = current_setting('app.tenant_id', true)
                        AND (
                            {col} = current_setting('app.user_id', true)
                            OR current_setting('app.role', true) = 'platform_admin'
                        )
                    )
                    WITH CHECK (
                        tenant_id = current_setting('app.tenant_id', true)
                        AND (
                            {col} = current_setting('app.user_id', true)
                            OR current_setting('app.role', true) = 'platform_admin'
                        )
                    )
                    """,
                ]
            )
        rls_stmts.extend(
            [
                "ALTER TABLE runtime_mcp_servers ENABLE ROW LEVEL SECURITY",
                "ALTER TABLE runtime_mcp_servers FORCE ROW LEVEL SECURITY",
                "DROP POLICY IF EXISTS tenant_user_isolation ON runtime_mcp_servers",
                """
                CREATE POLICY tenant_user_isolation ON runtime_mcp_servers
                USING (
                    tenant_id = current_setting('app.tenant_id', true)
                    AND (
                        owner_scope = 'tenant'
                        OR owner_user_id = current_setting('app.user_id', true)
                        OR current_setting('app.role', true) = 'platform_admin'
                    )
                )
                WITH CHECK (
                    tenant_id = current_setting('app.tenant_id', true)
                    AND (
                        owner_user_id = current_setting('app.user_id', true)
                        OR current_setting('app.role', true) = 'platform_admin'
                    )
                )
                """,
            ]
        )
        self.rls_enabled = False
        try:
            with self._pool.connection() as conn:
                for stmt in rls_stmts:
                    conn.execute(stmt)
            self.rls_enabled = True
        except Exception as exc:
            self.rls_enabled = False
            logger.error("PostgreSQL RLS policy initialization failed: %s", exc)
            if self._require_rls:
                raise RuntimeError(f"PostgreSQL RLS initialization failed (fail-closed): {exc}") from exc

    @contextmanager
    def tenant_scoped_connection(
        self,
        tenant_id: str,
        user_id: str,
        role: str = "viewer",
    ) -> Iterator[Any]:
        """开启事务并切换至受限非超级用户角色 `boardops_app`，触发 PostgreSQL 内核级 RLS 隔离。"""
        with self._pool.connection() as conn, conn.transaction():
            if self.rls_enabled:
                conn.execute("SET LOCAL ROLE boardops_app")
                conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
                conn.execute("SELECT set_config('app.user_id', %s, true)", (user_id,))
                conn.execute("SELECT set_config('app.role', %s, true)", (role,))
            yield conn

    def close(self) -> None:
        self._pool.close()

    # ==================== Trace 审计追踪 ====================

    def save_trace(
        self,
        *,
        endpoint: str,
        provider: str,
        model: str,
        latency_ms: float,
        input_summary: str,
        output_summary: str,
        total_tokens: int = 0,
        cache_hit: bool = False,
        verified: bool | None = None,
        retry_count: int = 0,
        detail: dict[str, Any] | None = None,
        tenant_id: str = "default",
    ) -> str:
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO request_traces (
                    trace_id, tenant_id, created_at, endpoint, provider, model, cache_hit,
                    verified, retry_count, latency_ms, total_tokens,
                    input_summary, output_summary, detail_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    trace_id,
                    tenant_id,
                    now,
                    endpoint,
                    provider,
                    model,
                    cache_hit,
                    verified,
                    retry_count,
                    round(latency_ms, 2),
                    total_tokens,
                    input_summary[:240],
                    output_summary[:320],
                    json.dumps(detail or {}, ensure_ascii=False),
                ),
            )
        return trace_id

    def list_recent_traces(self, limit: int = 20, *, tenant_id: str | None = None) -> list[TraceRecord]:
        with self._pool.connection() as conn:
            if tenant_id is not None:
                rows = conn.execute(
                    "SELECT * FROM request_traces WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM request_traces ORDER BY created_at DESC LIMIT %s",
                    (limit,),
                ).fetchall()
        return [self._row_to_trace(r, include_detail=False) for r in rows]

    def get_trace(self, trace_id: str, *, tenant_id: str | None = None) -> TraceRecord | None:
        with self._pool.connection() as conn:
            if tenant_id is not None:
                row = conn.execute(
                    "SELECT * FROM request_traces WHERE trace_id = %s AND tenant_id = %s",
                    (trace_id, tenant_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM request_traces WHERE trace_id = %s",
                    (trace_id,),
                ).fetchone()
        return self._row_to_trace(row, include_detail=True) if row else None

    @staticmethod
    def _row_to_trace(row: dict[str, Any], *, include_detail: bool) -> TraceRecord:
        detail_val = row["detail_json"]
        if include_detail and isinstance(detail_val, str):
            detail_val = json.loads(detail_val)
        return TraceRecord(
            trace_id=row["trace_id"],
            created_at=row["created_at"],
            endpoint=row["endpoint"],
            provider=row["provider"],
            model=row["model"],
            cache_hit=bool(row["cache_hit"]),
            verified=row["verified"],
            retry_count=int(row["retry_count"]),
            latency_ms=float(row["latency_ms"]),
            total_tokens=int(row["total_tokens"]),
            input_summary=row["input_summary"],
            output_summary=row["output_summary"],
            detail=dict(detail_val or {}) if include_detail else {},
        )

    # ==================== 多轮会话记忆 ====================

    def append_turn(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
                (session_id, tenant_id, owner_user_id, role, content, now),
            )

    def get_trimmed_history(
        self,
        session_id: str,
        *,
        max_chars: int = 3200,
        max_recent_turns: int = 8,
        tenant_id: str | None = None,
    ) -> list[MemoryTurn]:
        with self._pool.connection() as conn:
            if tenant_id is not None:
                anchor_rows = conn.execute(
                    "SELECT role, content, created_at FROM conversation_turns WHERE session_id = %s AND tenant_id = %s AND role = 'system_context' ORDER BY id DESC LIMIT 1",
                    (session_id, tenant_id),
                ).fetchall()
                recent_rows = conn.execute(
                    "SELECT role, content, created_at FROM conversation_turns WHERE session_id = %s AND tenant_id = %s AND role != 'system_context' ORDER BY id DESC LIMIT %s",
                    (session_id, tenant_id, max(1, max_recent_turns)),
                ).fetchall()
            else:
                anchor_rows = conn.execute(
                    "SELECT role, content, created_at FROM conversation_turns WHERE session_id = %s AND role = 'system_context' ORDER BY id DESC LIMIT 1",
                    (session_id,),
                ).fetchall()
                recent_rows = conn.execute(
                    "SELECT role, content, created_at FROM conversation_turns WHERE session_id = %s AND role != 'system_context' ORDER BY id DESC LIMIT %s",
                    (session_id, max(1, max_recent_turns)),
                ).fetchall()

        anchors = [MemoryTurn(role=r["role"], content=r["content"], created_at=r["created_at"]) for r in anchor_rows]
        dialog = [MemoryTurn(role=r["role"], content=r["content"], created_at=r["created_at"]) for r in reversed(recent_rows)]
        if not anchors and not dialog:
            return []
        budget = max_chars - sum(len(a.content) for a in anchors)
        kept_dialog: list[MemoryTurn] = []
        used = 0
        for t in reversed(dialog):
            if used + len(t.content) > budget and kept_dialog:
                break
            kept_dialog.append(t)
            used += len(t.content)
        kept_dialog.reverse()
        return anchors + kept_dialog

    # ==================== 人工审批工单 ====================

    def upsert_approval_ticket(
        self,
        *,
        thread_id: str,
        scenario_id: str,
        action_name: str,
        target_device: str,
        status: str,
        payload: dict[str, Any],
        approver: str | None = None,
        approval_token: str | None = None,
        result: dict[str, Any] | None = None,
        tenant_id: str = "default",
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO approval_tickets (
                    thread_id, tenant_id, scenario_id, action_name, target_device, status,
                    approver, approval_token, payload_json, result_json, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                ON CONFLICT(thread_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    approver = COALESCE(EXCLUDED.approver, approval_tickets.approver),
                    approval_token = COALESCE(EXCLUDED.approval_token, approval_tickets.approval_token),
                    result_json = COALESCE(EXCLUDED.result_json, approval_tickets.result_json),
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    thread_id,
                    tenant_id,
                    scenario_id,
                    action_name,
                    target_device,
                    status,
                    approver,
                    approval_token,
                    json.dumps(payload, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    now,
                    now,
                ),
            )

    def get_approval_ticket(self, thread_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            if tenant_id is not None:
                row = conn.execute(
                    "SELECT * FROM approval_tickets WHERE thread_id = %s AND tenant_id = %s",
                    (thread_id, tenant_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM approval_tickets WHERE thread_id = %s",
                    (thread_id,),
                ).fetchone()
        if not row:
            return None
        return self._decode_ticket_row(row)

    def list_approval_tickets(self, limit: int = 30, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            if tenant_id is not None:
                rows = conn.execute(
                    "SELECT * FROM approval_tickets WHERE tenant_id = %s ORDER BY updated_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approval_tickets ORDER BY updated_at DESC LIMIT %s",
                    (limit,),
                ).fetchall()
        return [self._decode_ticket_row(r) for r in rows]

    @staticmethod
    def _decode_ticket_row(row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload_json"]
        result = row["result_json"]
        return {
            "thread_id": row["thread_id"],
            "tenant_id": row.get("tenant_id", "default"),
            "scenario_id": row["scenario_id"],
            "action_name": row["action_name"],
            "target_device": row["target_device"],
            "status": row["status"],
            "approver": row["approver"],
            "payload": json.loads(payload) if isinstance(payload, str) else payload,
            "result": json.loads(result) if isinstance(result, str) else result,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ==================== 高危写工具幂等键 ====================

    def claim_idempotency_key(
        self,
        *,
        idempotency_key: str,
        action_name: str,
        thread_id: str,
        target_device: str,
    ) -> bool:
        """原子占位认领幂等键（多副本并发执行写工具前必须先抢占，避免竞态双重执行）。"""
        now = datetime.now(UTC).isoformat()
        placeholder = json.dumps({"__in_progress__": True, "action_name": action_name, "target_device": target_device})
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO action_idempotency_keys (
                    idempotency_key, action_name, thread_id, target_device, result_json, created_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT(idempotency_key) DO NOTHING
                RETURNING idempotency_key
                """,
                (idempotency_key, action_name, thread_id, target_device, placeholder, now),
            ).fetchone()
        return row is not None

    def get_idempotency_result(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT result_json FROM action_idempotency_keys WHERE idempotency_key = %s",
                (idempotency_key,),
            ).fetchone()
        if not row:
            return None
        val = row["result_json"]
        parsed = json.loads(val) if isinstance(val, str) else dict(val)
        if parsed.get("__in_progress__"):
            return None
        return parsed

    def save_idempotency_result(
        self,
        *,
        idempotency_key: str,
        action_name: str,
        thread_id: str,
        target_device: str,
        result: dict[str, Any],
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO action_idempotency_keys (
                    idempotency_key, action_name, thread_id, target_device, result_json, created_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    result_json = EXCLUDED.result_json
                WHERE COALESCE((action_idempotency_keys.result_json->>'__in_progress__')::boolean, false) = true
                """,
                (
                    idempotency_key,
                    action_name,
                    thread_id,
                    target_device,
                    json.dumps(result, ensure_ascii=False),
                    now,
                ),
            )

    # ==================== Transactional Outbox（文档异步入库） ====================

    def create_ingest_job_with_outbox(
        self,
        *,
        filename: str,
        file_path: str,
        doc_type: str,
        security_level: int,
        allowed_depts: list[str],
        topic: str = "rag.ingest.tasks",
    ) -> dict[str, Any]:
        """在同一个 PostgreSQL ACID 事务中原子写入 ingest_jobs 与 outbox_events，彻底消除双写丢消息。"""
        job_id = f"ing_{uuid.uuid4().hex[:12]}"
        event_id = f"ev_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        event_payload = {
            "event_id": event_id,
            "job_id": job_id,
            "filename": filename,
            "file_path": file_path,
            "doc_type": doc_type,
            "security_level": security_level,
            "allowed_depts": allowed_depts,
            "created_at": now,
        }
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO ingest_jobs (
                    job_id, filename, file_path, doc_type, security_level,
                    allowed_depts_json, status, retry_count, chunk_count,
                    error_message, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, 'QUEUED', 0, 0, NULL, %s, %s)
                """,
                (
                    job_id,
                    filename,
                    file_path,
                    doc_type,
                    security_level,
                    json.dumps(allowed_depts, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO outbox_events (
                    event_id, topic, partition_key, payload_json, published, created_at
                ) VALUES (%s, %s, %s, %s::jsonb, FALSE, %s)
                """,
                (
                    event_id,
                    topic,
                    filename,
                    json.dumps(event_payload, ensure_ascii=False),
                    now,
                ),
            )
        return {"job_id": job_id, "event_id": event_id, "status": "QUEUED", "filename": filename}

    def update_ingest_job(
        self,
        job_id: str,
        *,
        status: str,
        retry_count: int | None = None,
        chunk_count: int | None = None,
        error_message: str | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                UPDATE ingest_jobs
                SET status = %s,
                    retry_count = COALESCE(%s, retry_count),
                    chunk_count = COALESCE(%s, chunk_count),
                    error_message = COALESCE(%s, error_message),
                    updated_at = %s
                WHERE job_id = %s
                """,
                (status, retry_count, chunk_count, error_message, now, job_id),
            )

    def get_ingest_job(self, job_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT * FROM ingest_jobs WHERE job_id = %s",
                (job_id,),
            ).fetchone()
        if not row:
            return None
        depts = row["allowed_depts_json"]
        return {
            "job_id": row["job_id"],
            "filename": row["filename"],
            "file_path": row["file_path"],
            "doc_type": row["doc_type"],
            "security_level": int(row["security_level"]),
            "allowed_depts": json.loads(depts) if isinstance(depts, str) else list(depts),
            "status": row["status"],
            "retry_count": int(row["retry_count"]),
            "chunk_count": int(row["chunk_count"]),
            "error_message": row["error_message"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def fetch_unpublished_outbox(self, limit: int = 20) -> list[dict[str, Any]]:
        """使用 FOR UPDATE SKIP LOCKED 并发安全拉取未发布 Outbox 事件，防止多副本 Worker 重复投递。"""
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                "SELECT * FROM outbox_events WHERE published = FALSE ORDER BY id ASC LIMIT %s FOR UPDATE SKIP LOCKED",
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            pl = r["payload_json"]
            out.append(
                {
                    "id": int(r["id"]),
                    "event_id": r["event_id"],
                    "topic": r["topic"],
                    "partition_key": r["partition_key"],
                    "payload": json.loads(pl) if isinstance(pl, str) else dict(pl),
                }
            )
        return out

    def mark_outbox_published(self, event_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE outbox_events SET published = TRUE, published_at = %s WHERE event_id = %s",
                (now, event_id),
            )

    # ==================== 实时告警风暴事故表 ====================

    def save_incident_record(
        self,
        *,
        incident_id: str,
        board_id: str,
        primary_device: str,
        primary_alarm_code: str,
        raw_event_count: int,
        unique_cluster_count: int,
        noise_reduction_pct: float,
        status: str,
        diagnosis: dict[str, Any],
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO incident_records (
                    incident_id, board_id, primary_device, primary_alarm_code,
                    raw_event_count, unique_cluster_count, noise_reduction_pct,
                    status, diagnosis_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT(incident_id) DO NOTHING
                """,
                (
                    incident_id,
                    board_id,
                    primary_device,
                    primary_alarm_code,
                    raw_event_count,
                    unique_cluster_count,
                    noise_reduction_pct,
                    status,
                    json.dumps(diagnosis, ensure_ascii=False),
                    now,
                ),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def list_incidents(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM incident_records ORDER BY created_at DESC LIMIT %s",
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            diag = r["diagnosis_json"]
            out.append(
                {
                    "incident_id": r["incident_id"],
                    "board_id": r["board_id"],
                    "primary_device": r["primary_device"],
                    "primary_alarm_code": r["primary_alarm_code"],
                    "raw_event_count": int(r["raw_event_count"]),
                    "unique_cluster_count": int(r["unique_cluster_count"]),
                    "noise_reduction_pct": float(r["noise_reduction_pct"]),
                    "status": r["status"],
                    "diagnosis": json.loads(diag) if isinstance(diag, str) else dict(diag),
                    "created_at": r["created_at"],
                }
            )
        return out

    def list_ingest_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM ingest_jobs ORDER BY updated_at DESC LIMIT %s",
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            depts = r["allowed_depts_json"]
            out.append(
                {
                    "job_id": r["job_id"],
                    "filename": r["filename"],
                    "doc_type": r["doc_type"],
                    "security_level": int(r["security_level"]),
                    "allowed_depts": json.loads(depts) if isinstance(depts, str) else list(depts),
                    "status": r["status"],
                    "retry_count": int(r["retry_count"]),
                    "chunk_count": int(r["chunk_count"]),
                    "error_message": r["error_message"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            )
        return out

    # ==================== V3.1 统一多轮会话与只读可观测聚合 ====================

    def upsert_chat_session(
        self,
        *,
        session_id: str,
        title: str,
        enabled_plugins: list[str],
        model_provider: str = "local",
        model_name: str = "",
        acl: dict[str, Any] | None = None,
        summary_text: str | None = None,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, tenant_id, owner_user_id, title, enabled_plugins_json,
                    model_provider, model_name, acl_json, summary_text, message_count, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s, 0, %s, %s)
                ON CONFLICT(session_id) DO UPDATE SET
                    title = CASE WHEN chat_sessions.title = '新对话' AND EXCLUDED.title != '新对话'
                                 THEN EXCLUDED.title ELSE chat_sessions.title END,
                    enabled_plugins_json = EXCLUDED.enabled_plugins_json,
                    model_provider = EXCLUDED.model_provider,
                    model_name = EXCLUDED.model_name,
                    acl_json = EXCLUDED.acl_json,
                    summary_text = COALESCE(%s, chat_sessions.summary_text),
                    updated_at = EXCLUDED.updated_at
                WHERE chat_sessions.tenant_id = EXCLUDED.tenant_id
                  AND chat_sessions.owner_user_id = EXCLUDED.owner_user_id
                """,
                (
                    session_id,
                    tenant_id,
                    owner_user_id,
                    title[:80],
                    json.dumps(enabled_plugins, ensure_ascii=False),
                    model_provider,
                    model_name,
                    json.dumps(acl or {}, ensure_ascii=False),
                    summary_text or "",
                    now,
                    now,
                    summary_text,
                ),
            )
        return self.get_chat_session(session_id) or {"session_id": session_id, "title": title}

    @staticmethod
    def _decode_session_row(r: dict[str, Any]) -> dict[str, Any]:
        ep = r["enabled_plugins_json"]
        acl = r["acl_json"]
        return {
            "session_id": r["session_id"],
            "tenant_id": r.get("tenant_id", "default"),
            "owner_user_id": r.get("owner_user_id", "u_oncall"),
            "title": r["title"],
            "enabled_plugins": json.loads(ep) if isinstance(ep, str) else list(ep),
            "model_provider": r["model_provider"],
            "model_name": r["model_name"],
            "acl": json.loads(acl) if isinstance(acl, str) else dict(acl),
            "summary_text": r["summary_text"],
            "message_count": int(r["message_count"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def get_chat_session(
        self,
        session_id: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any] | None:
        if tenant_id is not None and owner_user_id is not None:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "viewer") as conn:
                # 纵深防御：除 PG RLS 外显式附加 WHERE 租户与归属条件，杜绝 RLS 降级时 Fail-Open 跨租户泄露
                if role == "platform_admin":
                    r = conn.execute(
                        "SELECT * FROM chat_sessions WHERE session_id = %s AND tenant_id = %s",
                        (session_id, tenant_id),
                    ).fetchone()
                else:
                    r = conn.execute(
                        "SELECT * FROM chat_sessions WHERE session_id = %s AND tenant_id = %s AND owner_user_id = %s",
                        (session_id, tenant_id, owner_user_id),
                    ).fetchone()
            return self._decode_session_row(r) if r else None
        with self._pool.connection() as conn:
            r = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = %s",
                (session_id,),
            ).fetchone()
        return self._decode_session_row(r) if r else None

    def list_chat_sessions(
        self,
        limit: int = 50,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        if tenant_id is not None and owner_user_id is not None:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "viewer") as conn:
                if role == "platform_admin":
                    rows = conn.execute(
                        "SELECT * FROM chat_sessions WHERE tenant_id = %s ORDER BY updated_at DESC LIMIT %s",
                        (tenant_id, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM chat_sessions WHERE tenant_id = %s AND owner_user_id = %s ORDER BY updated_at DESC LIMIT %s",
                        (tenant_id, owner_user_id, limit),
                    ).fetchall()
            return [self._decode_session_row(r) for r in rows]
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_sessions ORDER BY updated_at DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [self._decode_session_row(r) for r in rows]

    def delete_chat_session(
        self,
        session_id: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> bool:
        existing = self.get_chat_session(
            session_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        if existing is None:
            return False
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute("DELETE FROM chat_sessions WHERE session_id = %s", (session_id,))
            conn.execute("DELETE FROM chat_messages WHERE session_id = %s", (session_id,))
            conn.execute("DELETE FROM conversation_turns WHERE session_id = %s", (session_id,))
            return bool(cur.rowcount and cur.rowcount > 0)

    def append_chat_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        blocks: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO chat_messages (
                    session_id, tenant_id, owner_user_id, role, content, blocks_json, meta_json, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
                RETURNING id
                """,
                (
                    session_id,
                    tenant_id,
                    owner_user_id,
                    role,
                    content,
                    json.dumps(blocks or [], ensure_ascii=False),
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            ).fetchone()
            conn.execute(
                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = %s WHERE session_id = %s",
                (now, session_id),
            )
            return int(row["id"]) if row else 0

    def list_chat_messages(self, session_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE session_id = %s ORDER BY id ASC LIMIT %s",
                (session_id, limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            bl = r["blocks_json"]
            mt = r["meta_json"]
            out.append(
                {
                    "id": int(r["id"]),
                    "session_id": r["session_id"],
                    "role": r["role"],
                    "content": r["content"],
                    "blocks": json.loads(bl) if isinstance(bl, str) else list(bl),
                    "meta": json.loads(mt) if isinstance(mt, str) else dict(mt),
                    "created_at": r["created_at"],
                }
            )
        return out

    def compact_chat_session(self, session_id: str, summary_text: str) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "DELETE FROM conversation_turns WHERE session_id = %s",
                (session_id,),
            )
            conn.execute(
                "INSERT INTO conversation_turns (session_id, role, content, created_at) VALUES (%s, 'system_context', %s, %s)",
                (session_id, summary_text, now),
            )
            conn.execute(
                "UPDATE chat_sessions SET summary_text = %s, updated_at = %s WHERE session_id = %s",
                (summary_text, now, session_id),
            )
            return {
                "session_id": session_id,
                "compacted_turns_removed": int(cur.rowcount or 0),
                "summary_chars": len(summary_text),
                "summary_text": summary_text,
            }

    # ==================== v4.0 IAM / 多租户 / API Key / 审计 ====================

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
                    json.dumps(allowed_models or ["*"], ensure_ascii=False),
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
        with self._pool.connection() as conn:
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
            "quota_daily_tokens": int(r["quota_daily_tokens"]) if r["quota_daily_tokens"] is not None else None,
            "is_active": bool(r["is_active"]),
            "created_at": r["created_at"],
            "last_login_at": r["last_login_at"],
        }
        if include_hash:
            d["password_hash"] = r["password_hash"]
        return d

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            r = conn.execute("SELECT * FROM users WHERE username = %s", (username,)).fetchone()
        return self._decode_user_row(r, include_hash=True) if r else None

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            r = conn.execute("SELECT * FROM users WHERE user_id = %s", (user_id,)).fetchone()
        return self._decode_user_row(r, include_hash=True) if r else None

    def list_users(self, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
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
        if not sets:
            u = self.get_user_by_id(user_id)
            if u:
                u.pop("password_hash", None)
            return u
        vals.extend([user_id, tenant_id])
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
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

    def list_api_keys(self, *, tenant_id: str = "default", user_id: str | None = None) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            if user_id is not None:
                rows = conn.execute(
                    "SELECT * FROM api_keys WHERE tenant_id = %s AND user_id = %s ORDER BY created_at DESC",
                    (tenant_id, user_id),
                ).fetchall()
            else:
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
        with self._pool.connection() as conn:
            if owner_user_id is not None:
                cur = conn.execute(
                    "UPDATE api_keys SET revoked_at = %s WHERE key_id = %s AND tenant_id = %s AND user_id = %s",
                    (now, key_id, tenant_id, owner_user_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE api_keys SET revoked_at = %s WHERE key_id = %s AND tenant_id = %s",
                    (now, key_id, tenant_id),
                )
            return bool(cur.rowcount and cur.rowcount > 0)

    def touch_api_key_used(self, key_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO iam_audit_logs (audit_id, actor_user_id, tenant_id, action, target_id, detail_json, created_at)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
                """,
                (aid, actor_user_id, tenant_id, action, target_id, json.dumps(detail or {}, ensure_ascii=False), now),
            )
        return aid

    def list_iam_audit_logs(self, *, tenant_id: str = "default", limit: int = 50) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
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
        return self.get_tool_checkpoint(checkpoint_id) or {"checkpoint_id": checkpoint_id}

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
        with self._pool.connection() as conn:
            r = conn.execute(
                "SELECT * FROM tool_approval_checkpoints WHERE checkpoint_id = %s",
                (checkpoint_id,),
            ).fetchone()
        if not r:
            return None
        if tenant_id is not None and r["tenant_id"] != tenant_id:
            return None
        if owner_user_id is not None and role not in {"platform_admin", "oncall_admin"} and r["owner_user_id"] != owner_user_id:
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
    ) -> bool:
        """原子状态认领（pending -> executing/rejected），杜绝双击或跨副本并发双重执行写操作。"""
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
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
    ) -> dict[str, Any] | None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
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
        return self.get_tool_checkpoint(checkpoint_id)

    def list_tool_checkpoints(self, limit: int = 50, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            if tenant_id is not None:
                rows = conn.execute(
                    "SELECT * FROM tool_approval_checkpoints WHERE tenant_id = %s ORDER BY updated_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
            else:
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
        with self._pool.connection() as conn:
            conn.execute(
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
        row = self.get_runtime_mcp_server(server_id) or {}
        row.pop("encrypted_headers", None)
        return row

    def get_runtime_mcp_server(self, server_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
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
            with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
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
        with self._pool.connection() as conn:
            if tenant_id:
                rows = conn.execute(
                    "SELECT rating FROM message_feedback WHERE tenant_id = %s",
                    (tenant_id,),
                ).fetchall()
            else:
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

    def list_message_feedback(self, *, limit: int = 200, tenant_id: str | None = None) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            if tenant_id:
                rows = conn.execute(
                    "SELECT * FROM message_feedback WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
            else:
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
        with self._pool.connection() as conn:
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
                users_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE is_active = TRUE").fetchone()
                mcp_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM runtime_mcp_servers WHERE enabled = TRUE").fetchone()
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
            "verifier_pass_rate_pct": round(ver_pass / ver_total * 100.0, 1) if ver_total else 100.0,
            "avg_latency_ms": avg_ms,
            "p95_latency_ms": p95_ms,
            "total_tokens": tok_sum,
            "approvals_by_status": appr_map,
            "incidents_count": int(incidents["cnt"] or 0) if incidents else 0,
            "incidents_raw_events": int(incidents["raw_sum"] or 0) if incidents else 0,
            "incidents_avg_noise_reduction_pct": round(float(incidents["avg_nr"] or 0.0), 2) if incidents else 0.0,
            "ingest_jobs_by_status": {r["status"]: int(r["cnt"]) for r in ingests},
            "active_sessions": int(sess_cnt["cnt"] or 0) if sess_cnt else 0,
            "active_users": int(users_cnt["cnt"] or 0) if users_cnt else 0,
            "runtime_mcp_count": int(mcp_cnt["cnt"] or 0) if mcp_cnt else 0,
            "feedback": self.get_feedback_summary(tenant_id=tenant_id or "default"),
            "pg_rls_enabled": bool(getattr(self, "rls_enabled", False)),
        }


def create_trace_store(settings: Settings | None = None) -> TraceAndMemoryStore | PostgresTraceStore:
    """根据配置自动返回 PostgreSQL 分布式存储或单机 SQLite 存储。"""
    cfg = settings or get_settings()
    if cfg.pg_dsn.strip():
        return PostgresTraceStore(
            cfg.pg_dsn.strip(),
            require_rls=(cfg.pg_require_rls and not cfg.allow_dev_defaults and not cfg.demo_mode),
        )
    return TraceAndMemoryStore(cfg.trace_db_path)


def create_langgraph_checkpointer(settings: Settings | None = None) -> tuple[Any | None, Any | None]:
    """初始化 LangGraph 持久化 Checkpointer（返回 (checkpointer, pool_handle)）。

    配置 pg_dsn 时使用官方 `PostgresSaver`；未配置时返回 (None, None) 保持单机轻量模式。
    """
    cfg = settings or get_settings()
    if not cfg.pg_dsn.strip():
        return None, None

    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    pool = ConnectionPool(
        conninfo=cfg.pg_dsn.strip(),
        min_size=1,
        max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
    )
    saver = PostgresSaver(pool)
    saver.setup()
    return saver, pool
