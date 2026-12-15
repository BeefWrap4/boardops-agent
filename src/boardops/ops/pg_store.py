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
from boardops.ops.pg_repos import PgChatRepoMixin, PgHarnessRepoMixin, PgIamRepoMixin
from boardops.ops.store_protocol import MemoryTurn, TraceRecord
from boardops.ops.trace_store import TraceAndMemoryStore

logger = logging.getLogger(__name__)


class PostgresTraceStore(PgChatRepoMixin, PgIamRepoMixin, PgHarnessRepoMixin):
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
            """
            CREATE TABLE IF NOT EXISTS llm_providers (
                provider_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                name TEXT NOT NULL,
                provider_type TEXT NOT NULL DEFAULT 'openai_compat',
                base_url TEXT NOT NULL DEFAULT '',
                encrypted_api_key TEXT NOT NULL DEFAULT '',
                api_key_masked TEXT NOT NULL DEFAULT '',
                models_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                default_model TEXT NOT NULL DEFAULT '',
                is_default BOOLEAN NOT NULL DEFAULT FALSE,
                is_cloud BOOLEAN NOT NULL DEFAULT TRUE,
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                last_test_status TEXT NOT NULL DEFAULT '',
                last_test_latency_ms DOUBLE PRECISION,
                last_test_error TEXT NOT NULL DEFAULT '',
                last_tested_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_llm_providers_tenant ON llm_providers(tenant_id, enabled, is_default)",
            """
            CREATE TABLE IF NOT EXISTS kb_collections (
                collection_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                slug TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                default_security_level INTEGER NOT NULL DEFAULT 0,
                allowed_depts_json JSONB NOT NULL DEFAULT '["public"]'::jsonb,
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(tenant_id, slug)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_kb_collections_tenant ON kb_collections(tenant_id, updated_at)",
            """
            CREATE TABLE IF NOT EXISTS kb_documents (
                doc_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                collection_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                logical_source_file TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT '',
                byte_size BIGINT NOT NULL DEFAULT 0,
                sha256 TEXT NOT NULL DEFAULT '',
                security_level INTEGER NOT NULL DEFAULT 0,
                allowed_depts_json JSONB NOT NULL DEFAULT '["public"]'::jsonb,
                status TEXT NOT NULL DEFAULT 'indexed',
                chunk_count INTEGER NOT NULL DEFAULT 0,
                index_mode TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                storage_path TEXT NOT NULL DEFAULT '',
                uploaded_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_kb_documents_col ON kb_documents(tenant_id, collection_id, created_at)",
            """
            CREATE TABLE IF NOT EXISTS user_log_bundles (
                bundle_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                owner_user_id TEXT NOT NULL,
                name TEXT NOT NULL,
                source_filename TEXT NOT NULL,
                file_count INTEGER NOT NULL DEFAULT 0,
                total_bytes BIGINT NOT NULL DEFAULT 0,
                storage_dir TEXT NOT NULL DEFAULT '',
                last_health_status TEXT NOT NULL DEFAULT '',
                last_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_user_log_bundles_owner ON user_log_bundles(tenant_id, owner_user_id, created_at)",
            """
            CREATE TABLE IF NOT EXISTS projects (
                project_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                slug TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                repo_path TEXT NOT NULL DEFAULT '',
                repo_git_url TEXT NOT NULL DEFAULT '',
                kb_collection_ids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                default_plugins_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(tenant_id, slug)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_projects_tenant ON projects(tenant_id, updated_at)",
            """
            CREATE TABLE IF NOT EXISTS project_register_defs (
                reg_def_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                project_id TEXT NOT NULL,
                schema_id TEXT NOT NULL,
                device_name TEXT NOT NULL,
                register_name TEXT NOT NULL,
                address TEXT NOT NULL,
                bit_width INTEGER NOT NULL DEFAULT 32,
                read_only BOOLEAN NOT NULL DEFAULT FALSE,
                source_format TEXT NOT NULL DEFAULT 'yaml',
                source_filename TEXT NOT NULL DEFAULT '',
                datasheet_ref TEXT NOT NULL DEFAULT '',
                fields_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(tenant_id, project_id, schema_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_proj_reg_defs_proj ON project_register_defs(tenant_id, project_id)",
            """
            CREATE TABLE IF NOT EXISTS project_tickets (
                ticket_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                symptom TEXT NOT NULL DEFAULT '',
                target_module TEXT NOT NULL DEFAULT '',
                upstream_module TEXT NOT NULL DEFAULT '',
                reported_version TEXT NOT NULL DEFAULT '',
                log_bundle_id TEXT NOT NULL DEFAULT '',
                severity TEXT NOT NULL DEFAULT 'medium',
                status TEXT NOT NULL DEFAULT 'open',
                source TEXT NOT NULL DEFAULT 'manual',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_proj_tickets_proj ON project_tickets(tenant_id, project_id, updated_at)",
            """
            CREATE TABLE IF NOT EXISTS southbound_connections (
                connection_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                project_id TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                driver_type TEXT NOT NULL DEFAULT 'ssh',
                host TEXT NOT NULL DEFAULT '',
                port INTEGER NOT NULL DEFAULT 22,
                username TEXT NOT NULL DEFAULT '',
                auth_kind TEXT NOT NULL DEFAULT 'private_key',
                secret_encrypted TEXT NOT NULL DEFAULT '',
                secret_masked TEXT NOT NULL DEFAULT '',
                readonly_whitelist_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                max_sessions INTEGER NOT NULL DEFAULT 3,
                timeout_sec DOUBLE PRECISION NOT NULL DEFAULT 15.0,
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                last_health_status TEXT NOT NULL DEFAULT '',
                last_health_latency_ms DOUBLE PRECISION,
                last_health_error TEXT NOT NULL DEFAULT '',
                last_checked_at TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_southbound_conn_proj ON southbound_connections(tenant_id, project_id, enabled)",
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
                ("chat_sessions", "project_id", "TEXT NOT NULL DEFAULT ''"),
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
                logger.debug(
                    "PG action_idempotency_keys composite PK migration skipped: %s", pk_exc
                )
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
        """为全部 26 张多租户表启用 PostgreSQL 16 原生 FORCE Row-Level Security，兼容最小权限非超管角色接入。"""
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
            "llm_providers",
            "kb_collections",
            "kb_documents",
            "user_log_bundles",
            "projects",
            "project_register_defs",
            "project_tickets",
            "southbound_connections",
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
            ("user_log_bundles", "owner_user_id", "('platform_admin')"),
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
            "llm_providers",
            "kb_collections",
            "kb_documents",
            "projects",
            "project_register_defs",
            "project_tickets",
            "southbound_connections",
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
                    if (
                        role_info is None
                        or bool(role_info["rolsuper"])
                        or bool(role_info["rolbypassrls"])
                    ):
                        raise RuntimeError(
                            "Current superuser/BYPASSRLS role cannot SET LOCAL ROLE boardops_app"
                        ) from None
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
                    rls_map = {
                        r["relname"]: (bool(r["relrowsecurity"]), bool(r["relforcerowsecurity"]))
                        for r in rows
                    }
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
                raise RuntimeError(
                    f"PostgreSQL RLS initialization failed (fail-closed): {exc}"
                ) from exc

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
            row = conn.execute(
                "SELECT version FROM kb_metadata WHERE meta_key = 'global_kb_version'"
            ).fetchone()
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

    def list_recent_traces(
        self, limit: int = 20, *, tenant_id: str | None = None
    ) -> list[TraceRecord]:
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

        anchors = [
            MemoryTurn(role=r["role"], content=r["content"], created_at=r["created_at"])
            for r in anchor_rows
        ]
        dialog = [
            MemoryTurn(role=r["role"], content=r["content"], created_at=r["created_at"])
            for r in reversed(recent_rows)
        ]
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

    def get_approval_ticket(
        self, thread_id: str, *, tenant_id: str | None = None
    ) -> dict[str, Any] | None:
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

    def list_approval_tickets(
        self, limit: int = 30, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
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
                (
                    idempotency_key,
                    tenant_id,
                    action_name,
                    thread_id,
                    target_device,
                    placeholder,
                    lease_until,
                    now,
                    now_ts,
                ),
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
        return {
            "job_id": job_id,
            "event_id": event_id,
            "tenant_id": tenant_id,
            "status": "QUEUED",
            "filename": filename,
        }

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

    def list_incidents(
        self, limit: int = 50, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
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

    def list_ingest_jobs(
        self, limit: int = 50, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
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


def create_trace_store(
    settings: Settings | None = None,
) -> TraceAndMemoryStore | PostgresTraceStore:
    """根据配置自动返回 PostgreSQL 分布式存储或单机 SQLite 存储。"""
    cfg = settings or get_settings()
    if cfg.pg_dsn.strip():
        return PostgresTraceStore(
            cfg.pg_dsn.strip(),
            require_rls=(cfg.pg_require_rls and not cfg.allow_dev_defaults and not cfg.demo_mode),
        )
    return TraceAndMemoryStore(cfg.trace_db_path)


def create_langgraph_checkpointer(
    settings: Settings | None = None,
) -> tuple[Any | None, Any | None]:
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
