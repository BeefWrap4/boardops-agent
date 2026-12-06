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
import time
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

        from boardops.ops.net_guard import normalize_uri_password

        norm_dsn = normalize_uri_password(dsn)
        self.dsn = norm_dsn
        self._require_rls = require_rls
        self._pool = ConnectionPool(
            conninfo=norm_dsn,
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
                idempotency_key TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                action_name TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                target_device TEXT NOT NULL,
                result_json JSONB NOT NULL,
                locked_until DOUBLE PRECISION NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, idempotency_key)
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
                quota_daily_tokens BIGINT NOT NULL DEFAULT 500000,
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
                quota_daily_tokens BIGINT,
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
            """
            CREATE TABLE IF NOT EXISTS revoked_jtis (
                jti TEXT PRIMARY KEY,
                expires_at DOUBLE PRECISION NOT NULL,
                revoked_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_revoked_jtis_exp ON revoked_jtis(expires_at)",
            """
            CREATE TABLE IF NOT EXISTS kb_metadata (
                meta_key TEXT PRIMARY KEY,
                version BIGINT NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS session_events (
                seq BIGSERIAL PRIMARY KEY,
                session_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL DEFAULT 'u_oncall',
                event_type TEXT NOT NULL,
                payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_session_events_sid ON session_events(tenant_id, session_id, seq)",
            """
            CREATE TABLE IF NOT EXISTS user_plugin_settings (
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL,
                default_enabled_plugins_json JSONB,
                disabled_tools_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                plugin_configs_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                revision INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, owner_user_id)
            )
            """,
        ]
        self._can_set_role = True
        with self._pool.connection() as conn:
            for stmt in ddl_statements:
                try:
                    conn.execute(stmt)
                except Exception as ddl_exc:  # noqa: BLE001
                    # 兼容最小权限非建表角色（已由迁移脚本预建表时忽略权限告警，由下方 RLS 校验兜底）
                    logger.debug("PG DDL statement skipped under restricted role: %s", ddl_exc)
            # 历史表兼容迁移：补齐多租户、归属隔离、租约过期与 Outbox 原子认领列
            for tbl, col, col_def in (
                ("request_traces", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("request_traces", "owner_user_id", "TEXT NOT NULL DEFAULT 'u_oncall'"),
                ("conversation_turns", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("conversation_turns", "owner_user_id", "TEXT NOT NULL DEFAULT 'u_oncall'"),
                ("approval_tickets", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("approval_tickets", "session_id", "TEXT NOT NULL DEFAULT ''"),
                ("action_idempotency_keys", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("action_idempotency_keys", "locked_until", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
                ("incident_records", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("ingest_jobs", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("ingest_jobs", "lease_until", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
                ("chat_sessions", "tainted", "BOOLEAN NOT NULL DEFAULT FALSE"),
                ("chat_sessions", "pinned", "BOOLEAN NOT NULL DEFAULT FALSE"),
                ("outbox_events", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("outbox_events", "locked_until", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
                ("outbox_events", "attempts", "INTEGER NOT NULL DEFAULT 0"),
            ):
                try:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {col_def}")
                except Exception as mig_exc:  # noqa: BLE001
                    logger.debug("PG migration column %s.%s skipped: %s", tbl, col, mig_exc)
            # 历史单列主键 action_idempotency_keys(idempotency_key) 升级为多租户复合主键 (tenant_id, idempotency_key)
            try:
                conn.execute(
                    """
                    DO $$
                    DECLARE pk_cols text[];
                    BEGIN
                        SELECT array_agg(a.attname::text ORDER BY u.ord) INTO pk_cols
                        FROM pg_index i
                        JOIN unnest(i.indkey) WITH ORDINALITY AS u(attnum, ord) ON true
                        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = u.attnum
                        WHERE i.indrelid = 'action_idempotency_keys'::regclass AND i.indisprimary;
                        IF pk_cols = ARRAY['idempotency_key'] THEN
                            ALTER TABLE action_idempotency_keys DROP CONSTRAINT action_idempotency_keys_pkey;
                            ALTER TABLE action_idempotency_keys ADD PRIMARY KEY (tenant_id, idempotency_key);
                        END IF;
                    END $$;
                    """
                )
            except Exception as pk_exc:  # noqa: BLE001
                logger.debug("PG action_idempotency_keys composite PK migration skipped: %s", pk_exc)
            # 拓宽日配额列为 BIGINT，防止 32 位 INTEGER 溢出
            for alter_sql in (
                "ALTER TABLE tenants ALTER COLUMN quota_daily_tokens TYPE BIGINT",
                "ALTER TABLE users ALTER COLUMN quota_daily_tokens TYPE BIGINT",
            ):
                try:
                    conn.execute(alter_sql)
                except Exception as wide_exc:  # noqa: BLE001
                    logger.debug("PG BIGINT quota column migration skipped: %s", wide_exc)
        self._init_rls_policies()

    def _init_rls_policies(self) -> None:
        """为全部 16 张多租户表启用 PostgreSQL 16 原生 FORCE Row-Level Security，兼容最小权限非超管角色接入。"""
        all_rls_tables = (
            "chat_sessions",
            "chat_messages",
            "user_memories",
            "tool_approval_checkpoints",
            "api_keys",
            "message_feedback",
            "runtime_mcp_servers",
            "request_traces",
            "conversation_turns",
            "approval_tickets",
            "ingest_jobs",
            "incident_records",
            "users",
            "iam_audit_logs",
            "action_idempotency_keys",
            "outbox_events",
            "session_events",
            "user_plugin_settings",
        )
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
            ("chat_sessions", "owner_user_id", "('platform_admin')"),
            ("chat_messages", "owner_user_id", "('platform_admin')"),
            ("session_events", "owner_user_id", "('platform_admin')"),
            ("user_plugin_settings", "owner_user_id", "('platform_admin')"),
            ("conversation_turns", "owner_user_id", "('platform_admin')"),
            ("user_memories", "owner_user_id", "('platform_admin')"),
            ("tool_approval_checkpoints", "owner_user_id", "('platform_admin', 'oncall_admin')"),
            ("api_keys", "user_id", "('platform_admin')"),
            ("message_feedback", "user_id", "('platform_admin', 'oncall_admin')"),
        )
        for tbl, col, admin_roles_sql in owner_tables:
            rls_stmts.extend(
                [
                    f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY",
                    f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY",
                    f"DROP POLICY IF EXISTS tenant_user_isolation ON {tbl}",
                    f"""
                    CREATE POLICY tenant_user_isolation ON {tbl}
                    USING (
                        current_setting('app.system_lookup', true) = '1'
                        OR (
                            tenant_id = current_setting('app.tenant_id', true)
                            AND (
                                {col} = current_setting('app.user_id', true)
                                OR current_setting('app.role', true) IN {admin_roles_sql}
                            )
                        )
                    )
                    WITH CHECK (
                        current_setting('app.system_lookup', true) = '1'
                        OR (
                            tenant_id = current_setting('app.tenant_id', true)
                            AND (
                                {col} = current_setting('app.user_id', true)
                                OR current_setting('app.role', true) IN {admin_roles_sql}
                            )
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
                    current_setting('app.system_lookup', true) = '1'
                    OR (
                        tenant_id = current_setting('app.tenant_id', true)
                        AND (
                            owner_scope = 'tenant'
                            OR owner_user_id = current_setting('app.user_id', true)
                            OR current_setting('app.role', true) = 'platform_admin'
                        )
                    )
                )
                WITH CHECK (
                    current_setting('app.system_lookup', true) = '1'
                    OR (
                        tenant_id = current_setting('app.tenant_id', true)
                        AND (
                            owner_user_id = current_setting('app.user_id', true)
                            OR current_setting('app.role', true) = 'platform_admin'
                        )
                    )
                )
                """,
            ]
        )
        tenant_only_tables = (
            "request_traces",
            "approval_tickets",
            "ingest_jobs",
            "incident_records",
            "users",
            "iam_audit_logs",
            "action_idempotency_keys",
            "outbox_events",
        )
        for tbl in tenant_only_tables:
            rls_stmts.extend(
                [
                    f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY",
                    f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY",
                    f"DROP POLICY IF EXISTS tenant_isolation ON {tbl}",
                    f"""
                    CREATE POLICY tenant_isolation ON {tbl}
                    USING (
                        current_setting('app.system_lookup', true) = '1'
                        OR tenant_id = current_setting('app.tenant_id', true)
                    )
                    WITH CHECK (
                        current_setting('app.system_lookup', true) = '1'
                        OR tenant_id = current_setting('app.tenant_id', true)
                    )
                    """,
                ]
            )
        self.rls_enabled = False
        try:
            # 事务 + 事务级咨询锁原子执行全部 RLS DDL，彻底消除多副本滚动发布期间 DROP+CREATE POLICY 断流窗口与 DuplicateObject 竞争
            with self._pool.connection() as conn, conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(74829104)")
                for stmt in rls_stmts:
                    conn.execute(stmt)
                # 实测 SET LOCAL ROLE boardops_app（兼容 PG 16 非超级用户建表但无 SET 权限场景）
                can_set = False
                try:
                    conn.execute("SAVEPOINT sp_probe_role")
                    conn.execute("SET LOCAL ROLE boardops_app")
                    can_set = True
                    conn.execute("ROLLBACK TO SAVEPOINT sp_probe_role")
                except Exception:  # noqa: BLE001
                    conn.execute("ROLLBACK TO SAVEPOINT sp_probe_role")
                    role_info = conn.execute(
                        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    ).fetchone()
                    if role_info is None or bool(role_info["rolsuper"]) or bool(role_info["rolbypassrls"]):
                        raise RuntimeError("Current superuser/BYPASSRLS role cannot SET LOCAL ROLE boardops_app") from None
            self.rls_enabled = True
            self._can_set_role = can_set
        except Exception as exc:
            # 兜底探测（如 RDS/Cloud SQL 最小权限运行账号）：必须同时验证全部 16 表 FORCE RLS、存在活跃策略、且当前连接角色无 SUPERUSER/BYPASSRLS 绕过权
            try:
                with self._pool.connection() as conn:
                    rows = conn.execute(
                        """
                        SELECT relname, relrowsecurity, relforcerowsecurity
                        FROM pg_class
                        WHERE relnamespace = current_schema()::regnamespace
                          AND relname = ANY(%s)
                        """,
                        (list(all_rls_tables),),
                    ).fetchall()
                    rls_map = {r["relname"]: (bool(r["relrowsecurity"]), bool(r["relforcerowsecurity"])) for r in rows}
                    pol_rows = conn.execute(
                        """
                        SELECT DISTINCT tablename
                        FROM pg_policies
                        WHERE schemaname = current_schema()
                          AND tablename = ANY(%s)
                        """,
                        (list(all_rls_tables),),
                    ).fetchall()
                    pol_tables = {str(r["tablename"]) for r in pol_rows}
                    role_info = conn.execute(
                        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    ).fetchone()
                    can_set_role = False
                    try:
                        with conn.transaction():
                            conn.execute("SET LOCAL ROLE boardops_app")
                            can_set_role = True
                    except Exception:  # noqa: BLE001
                        can_set_role = False
                    role_is_restricted = bool(
                        role_info is not None
                        and not bool(role_info["rolsuper"])
                        and not bool(role_info["rolbypassrls"])
                    )
                    if (
                        all(rls_map.get(t) == (True, True) for t in all_rls_tables)
                        and all(t in pol_tables for t in all_rls_tables)
                        and (can_set_role or role_is_restricted)
                    ):
                        self.rls_enabled = True
                        self._can_set_role = can_set_role
                        logger.info(
                            "PostgreSQL FORCE RLS verified on all %d tables (can_set_role=%s, restricted_user=%s).",
                            len(all_rls_tables),
                            can_set_role,
                            role_is_restricted,
                        )
                        return
            except Exception as probe_exc:  # noqa: BLE001
                logger.debug("PG RLS catalog probe failed: %s", probe_exc)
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
        """开启事务并切换至受限非超级用户角色（若支持），强制触发 PostgreSQL 内核级 FORCE RLS 隔离。"""
        with self._pool.connection() as conn, conn.transaction():
            if self.rls_enabled:
                if self._can_set_role:
                    conn.execute("SET LOCAL ROLE boardops_app")
                conn.execute("SELECT set_config('app.system_lookup', '', true)")
                conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
                conn.execute("SELECT set_config('app.user_id', %s, true)", (user_id,))
                conn.execute("SELECT set_config('app.role', %s, true)", (role,))
            yield conn

    @contextmanager
    def _system_lookup_connection(self) -> Iterator[Any]:
        """仅供预鉴权查找（API Key/登录用户）与系统后台 Worker 使用的事务级受限系统上下文，事务结束自动归零。"""
        with self._pool.connection() as conn, conn.transaction():
            if self.rls_enabled:
                if self._can_set_role:
                    conn.execute("SET LOCAL ROLE boardops_app")
                conn.execute("SELECT set_config('app.system_lookup', '1', true)")
            yield conn

    def get_kb_version(self) -> int:
        with self._pool.connection() as conn:
            row = conn.execute("SELECT version FROM kb_metadata WHERE meta_key = 'global_kb_version'").fetchone()
            return int(row["version"]) if row else 1

    def bump_kb_version(self) -> int:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO kb_metadata (meta_key, version, updated_at)
                VALUES ('global_kb_version', 2, %s)
                ON CONFLICT(meta_key) DO UPDATE SET
                    version = kb_metadata.version + 1,
                    updated_at = EXCLUDED.updated_at
                RETURNING version
                """,
                (now,),
            ).fetchone()
            return int(row["version"]) if row else 2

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
        owner_user_id: str = "u_oncall",
    ) -> str:
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
            conn.execute(
                """
                INSERT INTO request_traces (
                    trace_id, tenant_id, owner_user_id, created_at, endpoint, provider, model, cache_hit,
                    verified, retry_count, latency_ms, total_tokens,
                    input_summary, output_summary, detail_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    trace_id,
                    tenant_id,
                    owner_user_id,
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
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, "", "oncall_admin")
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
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
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, "", "oncall_admin")
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
            conn.execute(
                "INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
                (session_id, tenant_id, owner_user_id, role, content, now),
            )

    def get_turn_owner(self, session_id: str) -> dict[str, str] | None:
        with self._system_lookup_connection() as conn:
            row = conn.execute(
                "SELECT tenant_id, owner_user_id FROM conversation_turns WHERE session_id = %s ORDER BY id ASC LIMIT 1",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        return {"tenant_id": str(row["tenant_id"]), "owner_user_id": str(row["owner_user_id"])}

    def get_trimmed_history(
        self,
        session_id: str,
        *,
        max_chars: int = 3200,
        max_recent_turns: int = 8,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[MemoryTurn]:
        where_parts = ["session_id = %s"]
        params: list[Any] = [session_id]
        if tenant_id is not None:
            where_parts.append("tenant_id = %s")
            params.append(tenant_id)
        if owner_user_id is not None and role != "platform_admin":
            where_parts.append("owner_user_id = %s")
            params.append(owner_user_id)
        where_sql = " AND ".join(where_parts)
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, owner_user_id or "", role or "viewer")
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
            anchor_rows = conn.execute(
                f"SELECT role, content, created_at FROM conversation_turns WHERE {where_sql} AND role = 'system_context' ORDER BY id DESC LIMIT 1",
                tuple(params),
            ).fetchall()
            recent_rows = conn.execute(
                f"SELECT role, content, created_at FROM conversation_turns WHERE {where_sql} AND role != 'system_context' ORDER BY id DESC LIMIT %s",
                (*params, max(1, max_recent_turns)),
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
        from psycopg import errors as pg_errors

        try:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                cur = conn.execute(
                    """
                    INSERT INTO approval_tickets (
                        thread_id, tenant_id, session_id, scenario_id, action_name, target_device, status,
                        approver, approval_token, payload_json, result_json, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        session_id = CASE WHEN approval_tickets.session_id = '' THEN EXCLUDED.session_id ELSE approval_tickets.session_id END,
                        status = EXCLUDED.status,
                        approver = COALESCE(EXCLUDED.approver, approval_tickets.approver),
                        approval_token = COALESCE(EXCLUDED.approval_token, approval_tickets.approval_token),
                        result_json = COALESCE(EXCLUDED.result_json, approval_tickets.result_json),
                        updated_at = EXCLUDED.updated_at
                    WHERE approval_tickets.tenant_id = EXCLUDED.tenant_id
                      AND approval_tickets.status IN ('PENDING', 'EXECUTING', 'REJECTING')
                    """,
                    (
                        thread_id,
                        tenant_id,
                        str(payload.get("session_id") or ""),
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
                if not cur.rowcount:
                    raise PermissionError(
                        f"Approval ticket '{thread_id}' already finalized or belongs to another tenant."
                    )
        except (pg_errors.InsufficientPrivilege, pg_errors.UniqueViolation) as exc:
            raise PermissionError(
                f"Approval ticket '{thread_id}' conflict or cross-tenant access denied."
            ) from exc

    def claim_approval_ticket(
        self,
        thread_id: str,
        *,
        tenant_id: str = "default",
        new_status: str = "EXECUTING",
        approver: str | None = None,
    ) -> bool:
        """原子状态跃迁（PENDING -> EXECUTING/REJECTED），杜绝并发审批绕过幂等双重执行硬件写。"""
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
            row = conn.execute(
                """
                UPDATE approval_tickets
                SET status = %s,
                    approver = COALESCE(%s, approver),
                    updated_at = %s
                WHERE thread_id = %s AND tenant_id = %s AND status = 'PENDING'
                RETURNING thread_id
                """,
                (new_status, approver, now, thread_id, tenant_id),
            ).fetchone()
        return row is not None

    def get_approval_ticket(self, thread_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                row = conn.execute(
                    "SELECT * FROM approval_tickets WHERE thread_id = %s AND tenant_id = %s",
                    (thread_id, tenant_id),
                ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
                row = conn.execute(
                    "SELECT * FROM approval_tickets WHERE thread_id = %s",
                    (thread_id,),
                ).fetchone()
        if not row:
            return None
        return self._decode_ticket_row(row)

    def list_approval_tickets(self, limit: int = 30, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                rows = conn.execute(
                    "SELECT * FROM approval_tickets WHERE tenant_id = %s ORDER BY updated_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
        else:
            with self._system_lookup_connection() as conn:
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
            "session_id": row.get("session_id", ""),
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
        tenant_id: str = "default",
        lease_sec: float = 120.0,
    ) -> bool:
        """原子占位认领幂等键（支持租户隔离与崩溃租约过期回收，防死锁与跨租户碰撞）。"""
        now = datetime.now(UTC).isoformat()
        now_ts = time.time()
        lease_until = now_ts + max(10.0, float(lease_sec))
        placeholder = json.dumps(
            {
                "__in_progress__": True,
                "action_name": action_name,
                "target_device": target_device,
                "tenant_id": tenant_id,
            }
        )
        with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
            row = conn.execute(
                """
                INSERT INTO action_idempotency_keys (
                    idempotency_key, tenant_id, action_name, thread_id, target_device, result_json, locked_until, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT(tenant_id, idempotency_key) DO UPDATE SET
                    action_name = EXCLUDED.action_name,
                    thread_id = EXCLUDED.thread_id,
                    target_device = EXCLUDED.target_device,
                    result_json = EXCLUDED.result_json,
                    locked_until = EXCLUDED.locked_until,
                    created_at = EXCLUDED.created_at
                WHERE COALESCE((action_idempotency_keys.result_json->>'__in_progress__')::boolean, false) = true
                  AND COALESCE(action_idempotency_keys.locked_until, 0) > 0
                  AND COALESCE(action_idempotency_keys.locked_until, 0) <= %s
                RETURNING idempotency_key
                """,
                (idempotency_key, tenant_id, action_name, thread_id, target_device, placeholder, lease_until, now, now_ts),
            ).fetchone()
        return row is not None

    def release_idempotency_key(
        self,
        *,
        idempotency_key: str,
        tenant_id: str = "default",
    ) -> bool:
        """仅删除尚未完成的 __in_progress__ 占位幂等键，防止令牌验签失败导致该键永久卡死返回 409。"""
        with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
            cur = conn.execute(
                """
                DELETE FROM action_idempotency_keys
                WHERE idempotency_key = %s AND tenant_id = %s
                  AND COALESCE((result_json->>'__in_progress__')::boolean, false) = true
                """,
                (idempotency_key, tenant_id),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def get_idempotency_result(
        self,
        idempotency_key: str,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                row = conn.execute(
                    "SELECT result_json FROM action_idempotency_keys WHERE idempotency_key = %s AND tenant_id = %s",
                    (idempotency_key, tenant_id),
                ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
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
        tenant_id: str = "default",
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
            conn.execute(
                """
                INSERT INTO action_idempotency_keys (
                    idempotency_key, tenant_id, action_name, thread_id, target_device, result_json, locked_until, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, 0, %s)
                ON CONFLICT(tenant_id, idempotency_key) DO UPDATE SET
                    result_json = EXCLUDED.result_json,
                    locked_until = 0
                WHERE COALESCE((action_idempotency_keys.result_json->>'__in_progress__')::boolean, false) = true
                """,
                (
                    idempotency_key,
                    tenant_id,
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
        tenant_id: str = "default",
        topic: str = "rag.ingest.tasks",
    ) -> dict[str, Any]:
        """在同一个 PostgreSQL ACID 事务中原子写入 ingest_jobs 与 outbox_events，彻底消除双写丢消息。"""
        job_id = f"ing_{uuid.uuid4().hex[:12]}"
        event_id = f"ev_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        event_payload = {
            "event_id": event_id,
            "job_id": job_id,
            "tenant_id": tenant_id,
            "filename": filename,
            "file_path": file_path,
            "doc_type": doc_type,
            "security_level": security_level,
            "allowed_depts": allowed_depts,
            "created_at": now,
        }
        with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
            conn.execute(
                """
                INSERT INTO ingest_jobs (
                    job_id, tenant_id, filename, file_path, doc_type, security_level,
                    allowed_depts_json, status, retry_count, chunk_count,
                    error_message, lease_until, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, 'QUEUED', 0, 0, NULL, 0, %s, %s)
                """,
                (
                    job_id,
                    tenant_id,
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
                    event_id, tenant_id, topic, partition_key, payload_json, published, locked_until, attempts, created_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, FALSE, 0, 0, %s)
                """,
                (
                    event_id,
                    tenant_id,
                    topic,
                    filename,
                    json.dumps(event_payload, ensure_ascii=False),
                    now,
                ),
            )
        return {"job_id": job_id, "event_id": event_id, "tenant_id": tenant_id, "status": "QUEUED", "filename": filename}

    def claim_ingest_job(self, job_id: str, *, lease_sec: float = 180.0) -> bool:
        """原子认领入库任务（QUEUED/RETRYING 或 PROCESSING 租约过期 -> PROCESSING），防重复并发且支持崩溃自愈。"""
        now = datetime.now(UTC).isoformat()
        now_ts = time.time()
        lease_until = now_ts + max(30.0, float(lease_sec))
        with self._system_lookup_connection() as conn:
            row = conn.execute(
                """
                UPDATE ingest_jobs
                SET status = 'PROCESSING', lease_until = %s, updated_at = %s
                WHERE job_id = %s
                  AND (
                      status IN ('QUEUED', 'RETRYING')
                      OR (status = 'PROCESSING' AND COALESCE(lease_until, 0) > 0 AND COALESCE(lease_until, 0) <= %s)
                  )
                RETURNING job_id
                """,
                (lease_until, now, job_id, now_ts),
            ).fetchone()
        return row is not None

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
        clear_lease = 0.0 if status in ("COMPLETED", "DLQ_FAILED", "RETRYING") else None
        with self._system_lookup_connection() as conn:
            conn.execute(
                """
                UPDATE ingest_jobs
                SET status = %s,
                    retry_count = COALESCE(%s, retry_count),
                    chunk_count = COALESCE(%s, chunk_count),
                    error_message = COALESCE(%s, error_message),
                    lease_until = COALESCE(%s, lease_until),
                    updated_at = %s
                WHERE job_id = %s
                  AND (status != 'COMPLETED' OR %s = 'COMPLETED')
                """,
                (status, retry_count, chunk_count, error_message, clear_lease, now, job_id, status),
            )

    def get_ingest_job(self, job_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        if tenant_id is not None:
            with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
                row = conn.execute(
                    "SELECT * FROM ingest_jobs WHERE job_id = %s AND tenant_id = %s",
                    (job_id, tenant_id),
                ).fetchone()
        else:
            with self._system_lookup_connection() as conn:
                row = conn.execute(
                    "SELECT * FROM ingest_jobs WHERE job_id = %s",
                    (job_id,),
                ).fetchone()
        if not row:
            return None
        depts = row["allowed_depts_json"]
        return {
            "job_id": row["job_id"],
            "tenant_id": row.get("tenant_id", "default"),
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

    def fetch_unpublished_outbox(
        self,
        limit: int = 20,
        *,
        lock_ttl_sec: float = 60.0,
        max_attempts: int = 5,
    ) -> list[dict[str, Any]]:
        """真正原子租约认领未发布 Outbox 事件（FOR UPDATE SKIP LOCKED + UPDATE RETURNING），防多副本重复发布与队头阻塞。"""
        now_ts = time.time()
        lease_until = now_ts + max(5.0, float(lock_ttl_sec))
        with self._system_lookup_connection() as conn:
            rows = conn.execute(
                """
                UPDATE outbox_events
                SET locked_until = %s,
                    attempts = COALESCE(attempts, 0) + 1
                WHERE id IN (
                    SELECT id FROM outbox_events
                    WHERE published = FALSE
                      AND COALESCE(locked_until, 0) <= %s
                      AND COALESCE(attempts, 0) < %s
                    ORDER BY id ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING *
                """,
                (lease_until, now_ts, max_attempts, limit),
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
                    "attempts": int(r.get("attempts") or 1),
                }
            )
        return out

    def mark_outbox_published(self, event_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._system_lookup_connection() as conn:
            conn.execute(
                "UPDATE outbox_events SET published = TRUE, published_at = %s, locked_until = 0 WHERE event_id = %s",
                (now, event_id),
            )

    def release_outbox_lock(self, event_id: str, *, backoff_sec: float = 5.0) -> None:
        with self._system_lookup_connection() as conn:
            conn.execute(
                "UPDATE outbox_events SET locked_until = %s WHERE event_id = %s AND published = FALSE",
                (time.time() + max(0.0, backoff_sec), event_id),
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
        tenant_id: str = "default",
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, "", "oncall_admin") as conn:
            cur = conn.execute(
                """
                INSERT INTO incident_records (
                    incident_id, tenant_id, board_id, primary_device, primary_alarm_code,
                    raw_event_count, unique_cluster_count, noise_reduction_pct,
                    status, diagnosis_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT(incident_id) DO NOTHING
                """,
                (
                    incident_id,
                    tenant_id,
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

    def list_incidents(self, limit: int = 50, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, "", "oncall_admin")
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
            if tenant_id is not None:
                rows = conn.execute(
                    "SELECT * FROM incident_records WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
            else:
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
                    "tenant_id": r.get("tenant_id", "default"),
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

    def list_ingest_jobs(self, limit: int = 50, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        ctx_cm = (
            self.tenant_scoped_connection(tenant_id, "", "oncall_admin")
            if tenant_id is not None
            else self._system_lookup_connection()
        )
        with ctx_cm as conn:
            if tenant_id is not None:
                rows = conn.execute(
                    "SELECT * FROM ingest_jobs WHERE tenant_id = %s ORDER BY updated_at DESC LIMIT %s",
                    (tenant_id, limit),
                ).fetchall()
            else:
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
                    "tenant_id": r.get("tenant_id", "default"),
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
        role: str = "viewer",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        from psycopg import errors as pg_errors

        try:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role) as conn:
                cur = conn.execute(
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
                      AND (chat_sessions.owner_user_id = EXCLUDED.owner_user_id OR %s = 'platform_admin')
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
                        role,
                    ),
                )
                if not cur.rowcount:
                    raise PermissionError(f"Chat session '{session_id}' belongs to another user or tenant.")
        except (pg_errors.InsufficientPrivilege, pg_errors.UniqueViolation) as exc:
            raise PermissionError(f"Chat session '{session_id}' conflict or access denied.") from exc
        return (
            self.get_chat_session(session_id, tenant_id=tenant_id, owner_user_id=owner_user_id, role=role)
            or {"session_id": session_id, "tenant_id": tenant_id, "owner_user_id": owner_user_id, "title": title}
        )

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
            "tainted": bool(r.get("tainted", False)),
            "pinned": bool(r.get("pinned", False)),
            "pending_approval_count": int(r.get("pending_approval_count") or 0),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def set_chat_session_tainted(
        self,
        session_id: str,
        *,
        tainted: bool = True,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
        role: str = "viewer",
    ) -> None:
        """持久化会话级外部污点标记，防止跨轮次污点蒸发绕过间接注入防线。"""
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, owner_user_id, role) as conn:
            conn.execute(
                "UPDATE chat_sessions SET tainted = %s, updated_at = %s WHERE session_id = %s AND tenant_id = %s",
                (bool(tainted), now, session_id, tenant_id),
            )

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
        with self._system_lookup_connection() as conn:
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
                        """
                        SELECT s.*,
                               (
                                   SELECT COUNT(*)
                                   FROM tool_approval_checkpoints c
                                   WHERE c.session_id = s.session_id
                                     AND c.tenant_id = s.tenant_id
                                     AND c.status = 'pending'
                               ) AS pending_approval_count
                        FROM chat_sessions s
                        WHERE s.tenant_id = %s
                        ORDER BY COALESCE(s.pinned, FALSE) DESC, s.updated_at DESC
                        LIMIT %s
                        """,
                        (tenant_id, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT s.*,
                               (
                                   SELECT COUNT(*)
                                   FROM tool_approval_checkpoints c
                                   WHERE c.session_id = s.session_id
                                     AND c.tenant_id = s.tenant_id
                                     AND c.status = 'pending'
                               ) AS pending_approval_count
                        FROM chat_sessions s
                        WHERE s.tenant_id = %s AND s.owner_user_id = %s
                        ORDER BY COALESCE(s.pinned, FALSE) DESC, s.updated_at DESC
                        LIMIT %s
                        """,
                        (tenant_id, owner_user_id, limit),
                    ).fetchall()
            return [self._decode_session_row(r) for r in rows]
        with self._system_lookup_connection() as conn:
            rows = conn.execute(
                """
                SELECT s.*,
                       (
                           SELECT COUNT(*)
                           FROM tool_approval_checkpoints c
                           WHERE c.session_id = s.session_id
                             AND c.tenant_id = s.tenant_id
                             AND c.status = 'pending'
                       ) AS pending_approval_count
                FROM chat_sessions s
                ORDER BY COALESCE(s.pinned, FALSE) DESC, s.updated_at DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [self._decode_session_row(r) for r in rows]

    def update_chat_session_meta(
        self,
        session_id: str,
        *,
        title: str | None = None,
        pinned: bool | None = None,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_chat_session(
            session_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        if existing is None:
            return None
        eff_tid = tenant_id or existing["tenant_id"]
        eff_uid = owner_user_id or existing["owner_user_id"]
        sets: list[str] = []
        vals: list[Any] = []
        if title is not None:
            sets.append("title = %s")
            vals.append(title.strip()[:80])
        if pinned is not None:
            sets.append("pinned = %s")
            vals.append(bool(pinned))
        if not sets:
            return existing
        if title is not None:
            sets.append("updated_at = %s")
            vals.append(datetime.now(UTC).isoformat())
        vals.extend([session_id, eff_tid])
        with self.tenant_scoped_connection(eff_tid, eff_uid, role or "viewer") as conn:
            conn.execute(
                f"UPDATE chat_sessions SET {', '.join(sets)} WHERE session_id = %s AND tenant_id = %s",
                tuple(vals),
            )
        return self.get_chat_session(
            session_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )

    def list_pending_session_checkpoints(
        self,
        session_id: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        if tenant_id is not None and owner_user_id is not None:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "viewer") as conn:
                if role in ("platform_admin", "oncall_admin"):
                    rows = conn.execute(
                        "SELECT * FROM tool_approval_checkpoints WHERE session_id = %s AND tenant_id = %s AND status = 'pending' ORDER BY created_at DESC LIMIT 5",
                        (session_id, tenant_id),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM tool_approval_checkpoints WHERE session_id = %s AND tenant_id = %s AND owner_user_id = %s AND status = 'pending' ORDER BY created_at DESC LIMIT 5",
                        (session_id, tenant_id, owner_user_id),
                    ).fetchall()
        else:
            with self._system_lookup_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM tool_approval_checkpoints WHERE session_id = %s AND status = 'pending' ORDER BY created_at DESC LIMIT 5",
                    (session_id,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            args_val = r["arguments_json"]
            if isinstance(args_val, str):
                args_val = json.loads(args_val or "{}")
            out.append(
                {
                    "checkpoint_id": r["checkpoint_id"],
                    "thread_id": r["checkpoint_id"],
                    "session_id": r["session_id"],
                    "plugin": r["plugin"],
                    "action_name": r["tool_name"],
                    "tool_name": r["tool_name"],
                    "arguments": args_val if isinstance(args_val, dict) else {},
                    "risk_level": r["risk_level"],
                    "tainted": bool(r["tainted"]),
                    "created_at": r["created_at"],
                }
            )
        return out

    def rename_chat_session(
        self,
        session_id: str,
        title: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_chat_session(
            session_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        if existing is None:
            return None
        eff_tid = tenant_id or existing["tenant_id"]
        eff_uid = owner_user_id or existing["owner_user_id"]
        clean_title = title.strip()[:80]
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(eff_tid, eff_uid, role or "viewer") as conn:
            conn.execute(
                "UPDATE chat_sessions SET title = %s, updated_at = %s WHERE session_id = %s AND tenant_id = %s",
                (clean_title, now, session_id, eff_tid),
            )
        return self.get_chat_session(
            session_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )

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
        eff_tid = tenant_id or existing["tenant_id"]
        eff_uid = owner_user_id or existing["owner_user_id"]
        with self.tenant_scoped_connection(eff_tid, eff_uid, role or "viewer") as conn:
            cur = conn.execute("DELETE FROM chat_sessions WHERE session_id = %s AND tenant_id = %s", (session_id, eff_tid))
            conn.execute("DELETE FROM chat_messages WHERE session_id = %s AND tenant_id = %s", (session_id, eff_tid))
            conn.execute("DELETE FROM conversation_turns WHERE session_id = %s AND tenant_id = %s", (session_id, eff_tid))
            conn.execute("DELETE FROM session_events WHERE session_id = %s AND tenant_id = %s", (session_id, eff_tid))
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id, "viewer") as conn:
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
                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = %s WHERE session_id = %s AND tenant_id = %s AND owner_user_id = %s",
                (now, session_id, tenant_id, owner_user_id),
            )
            return int(row["id"]) if row else 0

    def list_chat_messages(
        self,
        session_id: str,
        limit: int = 100,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        if tenant_id is not None and owner_user_id is not None:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "viewer") as conn:
                if role == "platform_admin":
                    rows = conn.execute(
                        "SELECT * FROM chat_messages WHERE session_id = %s AND tenant_id = %s ORDER BY id ASC LIMIT %s",
                        (session_id, tenant_id, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM chat_messages WHERE session_id = %s AND tenant_id = %s AND owner_user_id = %s ORDER BY id ASC LIMIT %s",
                        (session_id, tenant_id, owner_user_id, limit),
                    ).fetchall()
        else:
            with self._system_lookup_connection() as conn:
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

    def compact_chat_session(
        self,
        session_id: str,
        summary_text: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        sess = self.get_chat_session(session_id)
        eff_tid = tenant_id or (sess["tenant_id"] if sess else "default")
        eff_uid = owner_user_id or (sess["owner_user_id"] if sess else "u_oncall")
        with self.tenant_scoped_connection(eff_tid, eff_uid, "platform_admin") as conn:
            cur = conn.execute(
                "DELETE FROM conversation_turns WHERE session_id = %s AND tenant_id = %s",
                (session_id, eff_tid),
            )
            conn.execute(
                "INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at) VALUES (%s, %s, %s, 'system_context', %s, %s)",
                (session_id, eff_tid, eff_uid, summary_text, now),
            )
            conn.execute(
                "UPDATE chat_sessions SET summary_text = %s, updated_at = %s WHERE session_id = %s AND tenant_id = %s",
                (summary_text, now, session_id, eff_tid),
            )
            return {
                "session_id": session_id,
                "compacted_turns_removed": int(cur.rowcount or 0),
                "summary_chars": len(summary_text),
                "summary_text": summary_text,
            }

    def append_session_event(
        self,
        session_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
        role: str = "engineer",
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "engineer") as conn:
            row = conn.execute(
                """
                INSERT INTO session_events (session_id, tenant_id, owner_user_id, event_type, payload_json, created_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                RETURNING seq
                """,
                (
                    session_id,
                    tenant_id,
                    owner_user_id,
                    str(event_type),
                    json.dumps(payload or {}, ensure_ascii=False, default=str),
                    now,
                ),
            ).fetchone()
            return int(row["seq"]) if row else 0

    def list_session_events(
        self,
        session_id: str,
        limit: int = 200,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        if tenant_id is not None and owner_user_id is not None:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "viewer") as conn:
                if role == "platform_admin":
                    rows = conn.execute(
                        "SELECT * FROM session_events WHERE session_id = %s AND tenant_id = %s ORDER BY seq ASC LIMIT %s",
                        (session_id, tenant_id, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM session_events WHERE session_id = %s AND tenant_id = %s AND owner_user_id = %s ORDER BY seq ASC LIMIT %s",
                        (session_id, tenant_id, owner_user_id, limit),
                    ).fetchall()
        else:
            with self._system_lookup_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM session_events WHERE session_id = %s ORDER BY seq ASC LIMIT %s",
                    (session_id, limit),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            pl = r["payload_json"]
            out.append(
                {
                    "seq": int(r["seq"]),
                    "session_id": r["session_id"],
                    "event_type": r["event_type"],
                    "payload": json.loads(pl) if isinstance(pl, str) else dict(pl or {}),
                    "created_at": r["created_at"],
                }
            )
        return out

    def fork_chat_session(
        self,
        source_session_id: str,
        *,
        new_title: str | None = None,
        up_to_message_id: int | None = None,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
        role: str = "engineer",
    ) -> dict[str, Any]:
        src = self.get_chat_session(
            source_session_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        if src is None or (role != "platform_admin" and src.get("owner_user_id") != owner_user_id):
            raise KeyError(f"Session '{source_session_id}' not found or forbidden")

        new_sid = f"sess_fk_{uuid.uuid4().hex[:10]}"
        now = datetime.now(UTC).isoformat()
        title = (new_title or "").strip()[:128] or f"{src.get('title', '对话')[:28]} (分支)"
        src_msgs = self.list_chat_messages(
            source_session_id,
            limit=500,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        if up_to_message_id is not None:
            src_msgs = [m for m in src_msgs if int(m["id"]) <= int(up_to_message_id)]
        src_events = self.list_session_events(
            source_session_id,
            limit=500,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        eff_owner = str(src.get("owner_user_id") or owner_user_id)
        with self.tenant_scoped_connection(tenant_id, eff_owner, role or "engineer") as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, title, enabled_plugins_json, model_provider, model_name,
                    acl_json, summary_text, message_count, tenant_id, owner_user_id, tainted, created_at, updated_at
                ) VALUES (%s, %s, %s::jsonb, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    new_sid,
                    title,
                    json.dumps(src.get("enabled_plugins") or [], ensure_ascii=False),
                    src.get("model_provider") or "local",
                    src.get("model_name") or "",
                    json.dumps(src.get("acl") or {}, ensure_ascii=False),
                    src.get("summary_text") or "",
                    len(src_msgs),
                    tenant_id,
                    eff_owner,
                    bool(src.get("tainted")),
                    now,
                    now,
                ),
            )
            for m in src_msgs:
                conn.execute(
                    """
                    INSERT INTO chat_messages (session_id, tenant_id, owner_user_id, role, content, blocks_json, meta_json, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
                    """,
                    (
                        new_sid,
                        tenant_id,
                        eff_owner,
                        m["role"],
                        m["content"],
                        json.dumps(m.get("blocks") or [], ensure_ascii=False),
                        json.dumps(m.get("meta") or {}, ensure_ascii=False),
                        m.get("created_at") or now,
                    ),
                )
                if m["role"] in ("user", "assistant"):
                    conn.execute(
                        """
                        INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (new_sid, tenant_id, eff_owner, m["role"], str(m["content"])[:2000], m.get("created_at") or now),
                    )
            for ev in src_events:
                conn.execute(
                    """
                    INSERT INTO session_events (session_id, tenant_id, owner_user_id, event_type, payload_json, created_at)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                    """,
                    (
                        new_sid,
                        tenant_id,
                        eff_owner,
                        ev["event_type"],
                        json.dumps(ev.get("payload") or {}, ensure_ascii=False),
                        ev.get("created_at") or now,
                    ),
                )
            conn.execute(
                """
                INSERT INTO session_events (session_id, tenant_id, owner_user_id, event_type, payload_json, created_at)
                VALUES (%s, %s, %s, 'session/forked', %s::jsonb, %s)
                """,
                (
                    new_sid,
                    tenant_id,
                    eff_owner,
                    json.dumps(
                        {
                            "parent_session_id": source_session_id,
                            "inherited_messages": len(src_msgs),
                            "inherited_events": len(src_events),
                            "up_to_message_id": up_to_message_id,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
        forked = self.get_chat_session(new_sid, tenant_id=tenant_id, owner_user_id=eff_owner, role=role) or {
            "session_id": new_sid,
            "title": title,
        }
        forked["parent_session_id"] = source_session_id
        forked["inherited_messages"] = len(src_msgs)
        return forked

    def get_user_plugin_settings(
        self,
        *,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
        role: str | None = None,
    ) -> dict[str, Any]:
        from boardops.harness.plugin_settings import (
            normalize_disabled_tools,
            normalize_plugin_configs,
        )

        with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "engineer") as conn:
            row = conn.execute(
                """
                SELECT default_enabled_plugins_json, disabled_tools_json, plugin_configs_json, revision, updated_at
                FROM user_plugin_settings
                WHERE tenant_id = %s AND owner_user_id = %s
                """,
                (tenant_id, owner_user_id),
            ).fetchone()
        if not row:
            return {
                "default_enabled_plugins": None,
                "disabled_tools": [],
                "plugin_configs": normalize_plugin_configs(None),
                "revision": 0,
                "updated_at": "",
            }
        raw_enabled = row["default_enabled_plugins_json"]
        if isinstance(raw_enabled, str):
            raw_enabled = json.loads(raw_enabled)
        raw_disabled = row["disabled_tools_json"]
        if isinstance(raw_disabled, str):
            raw_disabled = json.loads(raw_disabled)
        raw_cfgs = row["plugin_configs_json"]
        if isinstance(raw_cfgs, str):
            raw_cfgs = json.loads(raw_cfgs)
        return {
            "default_enabled_plugins": [str(x) for x in raw_enabled] if isinstance(raw_enabled, list) else None,
            "disabled_tools": normalize_disabled_tools(raw_disabled),
            "plugin_configs": normalize_plugin_configs(raw_cfgs),
            "revision": int(row["revision"] or 1),
            "updated_at": str(row["updated_at"] or ""),
        }

    def save_user_plugin_settings(
        self,
        *,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
        role: str | None = None,
        default_enabled_plugins: Any = None,
        update_default_enabled: bool = False,
        disabled_tools: list[str] | None = None,
        plugin_configs: dict[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        from boardops.harness.plugin_settings import (
            normalize_disabled_tools,
            normalize_plugin_configs,
        )

        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "engineer") as conn:
            row = conn.execute(
                """
                SELECT default_enabled_plugins_json, disabled_tools_json, plugin_configs_json, revision
                FROM user_plugin_settings
                WHERE tenant_id = %s AND owner_user_id = %s
                FOR UPDATE
                """,
                (tenant_id, owner_user_id),
            ).fetchone()
            cur_rev = int(row["revision"]) if row else 0
            if expected_revision is not None and int(expected_revision) != cur_rev:
                raise ValueError(f"REVISION_CONFLICT:{cur_rev}")

            cur_enabled = row["default_enabled_plugins_json"] if row else None
            if isinstance(cur_enabled, str):
                cur_enabled = json.loads(cur_enabled)
            cur_disabled = row["disabled_tools_json"] if row else []
            if isinstance(cur_disabled, str):
                cur_disabled = json.loads(cur_disabled)
            cur_cfgs_raw = row["plugin_configs_json"] if row else None
            if isinstance(cur_cfgs_raw, str):
                cur_cfgs_raw = json.loads(cur_cfgs_raw)
            cur_cfgs = normalize_plugin_configs(cur_cfgs_raw)

            next_enabled = (
                ([str(x) for x in default_enabled_plugins] if isinstance(default_enabled_plugins, list) else None)
                if update_default_enabled
                else cur_enabled
            )
            next_disabled = normalize_disabled_tools(disabled_tools) if disabled_tools is not None else normalize_disabled_tools(cur_disabled)
            next_cfgs = normalize_plugin_configs(plugin_configs, base=cur_cfgs) if plugin_configs is not None else cur_cfgs
            next_rev = cur_rev + 1

            conn.execute(
                """
                INSERT INTO user_plugin_settings (
                    tenant_id, owner_user_id, default_enabled_plugins_json, disabled_tools_json,
                    plugin_configs_json, revision, updated_at
                ) VALUES (%s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s)
                ON CONFLICT (tenant_id, owner_user_id) DO UPDATE SET
                    default_enabled_plugins_json=EXCLUDED.default_enabled_plugins_json,
                    disabled_tools_json=EXCLUDED.disabled_tools_json,
                    plugin_configs_json=EXCLUDED.plugin_configs_json,
                    revision=EXCLUDED.revision,
                    updated_at=EXCLUDED.updated_at
                """,
                (
                    tenant_id,
                    owner_user_id,
                    json.dumps(next_enabled, ensure_ascii=False) if next_enabled is not None else None,
                    json.dumps(next_disabled, ensure_ascii=False),
                    json.dumps(next_cfgs, ensure_ascii=False),
                    next_rev,
                    now,
                ),
            )
        return {
            "default_enabled_plugins": next_enabled,
            "disabled_tools": next_disabled,
            "plugin_configs": next_cfgs,
            "revision": next_rev,
            "updated_at": now,
        }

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
            row = conn.execute("SELECT expires_at FROM revoked_jtis WHERE jti = %s", (jti,)).fetchone()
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
                    json.dumps(["*"] if allowed_models is None else allowed_models, ensure_ascii=False),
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
                    json.dumps(["*"] if allowed_models is None else allowed_models, ensure_ascii=False),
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
            "quota_daily_tokens": int(r["quota_daily_tokens"]) if r["quota_daily_tokens"] is not None else None,
            "is_active": bool(r["is_active"]),
            "created_at": r["created_at"],
            "last_login_at": r["last_login_at"],
        }
        if include_hash:
            d["password_hash"] = r["password_hash"]
        return d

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

    def list_api_keys(self, *, tenant_id: str = "default", user_id: str | None = None) -> list[dict[str, Any]]:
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
                (aid, actor_user_id, tenant_id, action, target_id, json.dumps(detail or {}, ensure_ascii=False), now),
            )
        return aid

    def list_iam_audit_logs(self, *, tenant_id: str = "default", limit: int = 50) -> list[dict[str, Any]]:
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
        return (
            self.get_tool_checkpoint(checkpoint_id, tenant_id=tenant_id, owner_user_id=owner_user_id)
            or {"checkpoint_id": checkpoint_id}
        )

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
            with self.tenant_scoped_connection(tenant_id, owner_user_id or "", role or "viewer") as conn:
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
        return self.get_tool_checkpoint(checkpoint_id, tenant_id=tenant_id, owner_user_id=reviewer, role=role)

    def list_tool_checkpoints(self, limit: int = 50, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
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
                    raise PermissionError(f"Runtime MCP server '{server_id}' belongs to another owner or tenant.")
        except (pg_errors.InsufficientPrivilege, pg_errors.UniqueViolation) as exc:
            raise PermissionError(f"Runtime MCP server '{server_id}' conflict or access denied.") from exc
        row = self.get_runtime_mcp_server(server_id, tenant_id=tenant_id, user_id=owner_user_id) or {}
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
            with self.tenant_scoped_connection(tenant_id, user_id or "", "platform_admin" if user_id is None else "viewer") as conn:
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
        with self.tenant_scoped_connection(tenant_id, owner_user_id or "", "platform_admin" if is_admin else "viewer") as conn:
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

    def list_message_feedback(self, *, limit: int = 200, tenant_id: str | None = None) -> list[dict[str, Any]]:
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
                users_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE is_active = TRUE").fetchone()
                mcp_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM runtime_mcp_servers WHERE enabled = TRUE").fetchone()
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

    from boardops.ops.net_guard import normalize_uri_password

    pool = ConnectionPool(
        conninfo=normalize_uri_password(cfg.pg_dsn.strip()),
        min_size=1,
        max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
    )
    saver = PostgresSaver(pool)
    saver.setup()
    return saver, pool
