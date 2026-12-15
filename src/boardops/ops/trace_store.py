"""SQLite 持久化可观测性 Trace 审计库 + 多轮会话记忆存储（含上下文预算滑动裁剪）。

作用：
1. 可观测性（Observability）：每次 RAG / Agent 请求落盘 trace_id、耗时、Token、是否命中缓存、
   Verifier 核验状态及完整明细 JSON，支持线上 Bad Case 事后回溯。
2. 长短期记忆（Memory）：按 session_id 持久化保存诊断背景摘要与多轮追问历史，通过字符/Token 预算
   滑动窗口裁剪历史轮次，防止多轮对话上下文爆炸。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from boardops.ops.sqlite_repos import (
    SqliteChatRepoMixin,
    SqliteHarnessRepoMixin,
    SqliteIamRepoMixin,
)
from boardops.ops.store_protocol import MemoryTurn, TraceRecord


class TraceAndMemoryStore(SqliteChatRepoMixin, SqliteIamRepoMixin, SqliteHarnessRepoMixin):
    """线程安全的轻量级 SQLite 审计追踪与多轮记忆存储（无需外部数据库即可单机持久化）。"""

    def __init__(self, db_path: Path | str = Path("./.local_data/boardops.db")) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._init_tables()

    def _init_tables(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS request_traces (
                    trace_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    verified INTEGER,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    latency_ms REAL NOT NULL,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    input_summary TEXT NOT NULL,
                    output_summary TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_traces_created ON request_traces(created_at DESC);

                CREATE TABLE IF NOT EXISTS conversation_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_turns_session ON conversation_turns(session_id, id);

                CREATE TABLE IF NOT EXISTS approval_tickets (
                    thread_id TEXT PRIMARY KEY,
                    scenario_id TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    target_device TEXT NOT NULL,
                    status TEXT NOT NULL,
                    approver TEXT,
                    approval_token TEXT,
                    payload_json TEXT NOT NULL,
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS action_idempotency_keys (
                    idempotency_key TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    action_name TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    target_device TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    locked_until REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, idempotency_key)
                );

                CREATE TABLE IF NOT EXISTS ingest_jobs (
                    job_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    doc_type TEXT,
                    security_level INTEGER NOT NULL DEFAULT 1,
                    allowed_depts_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outbox_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    topic TEXT NOT NULL,
                    partition_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    published INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    published_at TEXT
                );

                CREATE TABLE IF NOT EXISTS incident_records (
                    incident_id TEXT PRIMARY KEY,
                    board_id TEXT NOT NULL,
                    primary_device TEXT NOT NULL,
                    primary_alarm_code TEXT NOT NULL,
                    raw_event_count INTEGER NOT NULL,
                    unique_cluster_count INTEGER NOT NULL,
                    noise_reduction_pct REAL NOT NULL,
                    status TEXT NOT NULL,
                    diagnosis_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    owner_user_id TEXT NOT NULL DEFAULT 'u_oncall',
                    title TEXT NOT NULL,
                    enabled_plugins_json TEXT NOT NULL,
                    model_provider TEXT NOT NULL DEFAULT 'local',
                    model_name TEXT NOT NULL DEFAULT '',
                    acl_json TEXT NOT NULL DEFAULT '{}',
                    summary_text TEXT NOT NULL DEFAULT '',
                    message_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated ON chat_sessions(updated_at DESC);

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    owner_user_id TEXT NOT NULL DEFAULT 'u_oncall',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    blocks_json TEXT NOT NULL DEFAULT '[]',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, id);

                CREATE TABLE IF NOT EXISTS tenants (
                    tenant_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    quota_rpm INTEGER NOT NULL DEFAULT 120,
                    quota_daily_tokens INTEGER NOT NULL DEFAULT 500000,
                    allowed_models_json TEXT NOT NULL DEFAULT '["*"]',
                    created_at TEXT NOT NULL
                );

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
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_users_tenant ON users(tenant_id, username);

                CREATE TABLE IF NOT EXISTS api_keys (
                    key_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT UNIQUE NOT NULL,
                    scopes_json TEXT NOT NULL DEFAULT '["chat","rag","tools:read"]',
                    expires_at TEXT NOT NULL DEFAULT '',
                    revoked_at TEXT NOT NULL DEFAULT '',
                    last_used_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(tenant_id, user_id);

                CREATE TABLE IF NOT EXISTS iam_audit_logs (
                    audit_id TEXT PRIMARY KEY,
                    actor_user_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    action TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_iam_audit_created ON iam_audit_logs(created_at DESC);

                CREATE TABLE IF NOT EXISTS user_memories (
                    memory_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    owner_user_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    source_session_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_user_memories_owner ON user_memories(tenant_id, owner_user_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS tool_approval_checkpoints (
                    checkpoint_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    owner_user_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    plugin TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL DEFAULT '{}',
                    risk_level TEXT NOT NULL DEFAULT 'write',
                    tainted INTEGER NOT NULL DEFAULT 0,
                    idempotency_key TEXT NOT NULL,
                    loop_messages_json TEXT NOT NULL DEFAULT '[]',
                    pending_call_id TEXT NOT NULL DEFAULT '',
                    acl_json TEXT NOT NULL DEFAULT '{}',
                    reviewer TEXT NOT NULL DEFAULT '',
                    decision_comment TEXT NOT NULL DEFAULT '',
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tool_ckpts_owner ON tool_approval_checkpoints(tenant_id, owner_user_id, updated_at DESC);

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
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_runtime_mcp_owner ON runtime_mcp_servers(tenant_id, owner_user_id);

                CREATE TABLE IF NOT EXISTS message_feedback (
                    feedback_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    rating INTEGER NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    model_name TEXT NOT NULL DEFAULT '',
                    plugins_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_msg_feedback_created ON message_feedback(created_at DESC);

                CREATE TABLE IF NOT EXISTS revoked_jtis (
                    jti TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL,
                    revoked_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_revoked_jtis_exp ON revoked_jtis(expires_at);

                CREATE TABLE IF NOT EXISTS kb_metadata (
                    meta_key TEXT PRIMARY KEY,
                    version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    owner_user_id TEXT NOT NULL DEFAULT 'u_oncall',
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_session_events_sid ON session_events(session_id, seq);

                CREATE TABLE IF NOT EXISTS user_plugin_settings (
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    owner_user_id TEXT NOT NULL,
                    default_enabled_plugins_json TEXT,
                    disabled_tools_json TEXT NOT NULL DEFAULT '[]',
                    plugin_configs_json TEXT NOT NULL DEFAULT '{}',
                    revision INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, owner_user_id)
                );

                CREATE TABLE IF NOT EXISTS llm_providers (
                    provider_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    name TEXT NOT NULL,
                    provider_type TEXT NOT NULL DEFAULT 'openai_compat',
                    base_url TEXT NOT NULL DEFAULT '',
                    encrypted_api_key TEXT NOT NULL DEFAULT '',
                    api_key_masked TEXT NOT NULL DEFAULT '',
                    models_json TEXT NOT NULL DEFAULT '[]',
                    default_model TEXT NOT NULL DEFAULT '',
                    is_default INTEGER NOT NULL DEFAULT 0,
                    is_cloud INTEGER NOT NULL DEFAULT 1,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_test_status TEXT NOT NULL DEFAULT '',
                    last_test_latency_ms REAL,
                    last_test_error TEXT NOT NULL DEFAULT '',
                    last_tested_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_llm_providers_tenant ON llm_providers(tenant_id, enabled, is_default);

                CREATE TABLE IF NOT EXISTS kb_collections (
                    collection_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    default_security_level INTEGER NOT NULL DEFAULT 0,
                    allowed_depts_json TEXT NOT NULL DEFAULT '["public"]',
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(tenant_id, slug)
                );
                CREATE INDEX IF NOT EXISTS idx_kb_collections_tenant ON kb_collections(tenant_id, updated_at);

                CREATE TABLE IF NOT EXISTS kb_documents (
                    doc_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    collection_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    logical_source_file TEXT NOT NULL,
                    content_type TEXT NOT NULL DEFAULT '',
                    byte_size INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    security_level INTEGER NOT NULL DEFAULT 0,
                    allowed_depts_json TEXT NOT NULL DEFAULT '["public"]',
                    status TEXT NOT NULL DEFAULT 'indexed',
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    index_mode TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    storage_path TEXT NOT NULL DEFAULT '',
                    uploaded_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_kb_documents_col ON kb_documents(tenant_id, collection_id, created_at);

                CREATE TABLE IF NOT EXISTS user_log_bundles (
                    bundle_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    owner_user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    source_filename TEXT NOT NULL,
                    file_count INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    storage_dir TEXT NOT NULL DEFAULT '',
                    last_health_status TEXT NOT NULL DEFAULT '',
                    last_summary_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_user_log_bundles_owner ON user_log_bundles(tenant_id, owner_user_id, created_at);

                CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    repo_path TEXT NOT NULL DEFAULT '',
                    repo_git_url TEXT NOT NULL DEFAULT '',
                    kb_collection_ids_json TEXT NOT NULL DEFAULT '[]',
                    default_plugins_json TEXT NOT NULL DEFAULT '[]',
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(tenant_id, slug)
                );
                CREATE INDEX IF NOT EXISTS idx_projects_tenant ON projects(tenant_id, updated_at);

                CREATE TABLE IF NOT EXISTS project_register_defs (
                    reg_def_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    project_id TEXT NOT NULL,
                    schema_id TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    register_name TEXT NOT NULL,
                    address TEXT NOT NULL,
                    bit_width INTEGER NOT NULL DEFAULT 32,
                    read_only INTEGER NOT NULL DEFAULT 0,
                    source_format TEXT NOT NULL DEFAULT 'yaml',
                    source_filename TEXT NOT NULL DEFAULT '',
                    datasheet_ref TEXT NOT NULL DEFAULT '',
                    fields_json TEXT NOT NULL DEFAULT '[]',
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(tenant_id, project_id, schema_id)
                );
                CREATE INDEX IF NOT EXISTS idx_proj_reg_defs_proj ON project_register_defs(tenant_id, project_id);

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
                );
                CREATE INDEX IF NOT EXISTS idx_proj_tickets_proj ON project_tickets(tenant_id, project_id, updated_at);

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
                    readonly_whitelist_json TEXT NOT NULL DEFAULT '[]',
                    max_sessions INTEGER NOT NULL DEFAULT 3,
                    timeout_sec REAL NOT NULL DEFAULT 15.0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_health_status TEXT NOT NULL DEFAULT '',
                    last_health_latency_ms REAL,
                    last_health_error TEXT NOT NULL DEFAULT '',
                    last_checked_at TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_southbound_conn_proj ON southbound_connections(tenant_id, project_id, enabled);
                """
            )
            # 兼容既有 SQLite 文件：补齐多租户、归属隔离、租约过期与 Outbox 原子认领列
            for tbl in ("chat_sessions", "chat_messages", "conversation_turns", "request_traces"):
                cols = {
                    r["name"] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()
                }
                if "tenant_id" not in cols:
                    self._conn.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
                    )
                if "owner_user_id" not in cols:
                    self._conn.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT 'u_oncall'"
                    )
            for tbl in (
                "approval_tickets",
                "incident_records",
                "ingest_jobs",
                "action_idempotency_keys",
            ):
                cols = {
                    r["name"] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()
                }
                if "tenant_id" not in cols:
                    self._conn.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
                    )
            appr_cols = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(approval_tickets)").fetchall()
            }
            if "session_id" not in appr_cols:
                self._conn.execute(
                    "ALTER TABLE approval_tickets ADD COLUMN session_id TEXT NOT NULL DEFAULT ''"
                )
            idem_info = self._conn.execute("PRAGMA table_info(action_idempotency_keys)").fetchall()
            idem_cols = {r["name"] for r in idem_info}
            if "locked_until" not in idem_cols:
                self._conn.execute(
                    "ALTER TABLE action_idempotency_keys ADD COLUMN locked_until REAL NOT NULL DEFAULT 0"
                )
            # 存量单列主键表安全升级为 (tenant_id, idempotency_key) 联合主键，与 PG 保持一致
            idem_pks = [r["name"] for r in idem_info if int(r["pk"] or 0) > 0]
            if len(idem_pks) == 1 and idem_pks[0] == "idempotency_key":
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS action_idempotency_keys_v2 (
                        idempotency_key TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'default',
                        action_name TEXT NOT NULL,
                        thread_id TEXT NOT NULL,
                        target_device TEXT NOT NULL,
                        result_json TEXT NOT NULL,
                        locked_until REAL NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, idempotency_key)
                    )
                    """
                )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO action_idempotency_keys_v2 (
                        idempotency_key, tenant_id, action_name, thread_id, target_device,
                        result_json, locked_until, created_at
                    )
                    SELECT idempotency_key, COALESCE(tenant_id, 'default'), action_name, thread_id, target_device,
                           result_json, COALESCE(locked_until, 0), created_at
                    FROM action_idempotency_keys
                    """
                )
                self._conn.execute("DROP TABLE action_idempotency_keys")
                self._conn.execute(
                    "ALTER TABLE action_idempotency_keys_v2 RENAME TO action_idempotency_keys"
                )
            ing_cols = {
                r["name"] for r in self._conn.execute("PRAGMA table_info(ingest_jobs)").fetchall()
            }
            if "lease_until" not in ing_cols:
                self._conn.execute(
                    "ALTER TABLE ingest_jobs ADD COLUMN lease_until REAL NOT NULL DEFAULT 0"
                )
            cs_cols = {
                r["name"] for r in self._conn.execute("PRAGMA table_info(chat_sessions)").fetchall()
            }
            if "tainted" not in cs_cols:
                self._conn.execute(
                    "ALTER TABLE chat_sessions ADD COLUMN tainted INTEGER NOT NULL DEFAULT 0"
                )
            if "pinned" not in cs_cols:
                self._conn.execute(
                    "ALTER TABLE chat_sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"
                )
            if "project_id" not in cs_cols:
                self._conn.execute(
                    "ALTER TABLE chat_sessions ADD COLUMN project_id TEXT NOT NULL DEFAULT ''"
                )
            outbox_cols = {
                r["name"] for r in self._conn.execute("PRAGMA table_info(outbox_events)").fetchall()
            }
            if "tenant_id" not in outbox_cols:
                self._conn.execute(
                    "ALTER TABLE outbox_events ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
                )
            if "locked_until" not in outbox_cols:
                self._conn.execute(
                    "ALTER TABLE outbox_events ADD COLUMN locked_until REAL DEFAULT 0"
                )
            if "attempts" not in outbox_cols:
                self._conn.execute(
                    "ALTER TABLE outbox_events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.commit()

    def get_kb_version(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT version FROM kb_metadata WHERE meta_key = 'global_kb_version'"
            ).fetchone()
            return int(row["version"]) if row else 1

    def bump_kb_version(self) -> int:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT version FROM kb_metadata WHERE meta_key = 'global_kb_version'"
            ).fetchone()
            nxt = (int(row["version"]) + 1) if row else 2
            self._conn.execute(
                """
                INSERT INTO kb_metadata (meta_key, version, updated_at) VALUES ('global_kb_version', ?, ?)
                ON CONFLICT(meta_key) DO UPDATE SET version = ?, updated_at = ?
                """,
                (nxt, now, nxt, now),
            )
            return nxt

    def close(self) -> None:
        with self._lock:
            self._conn.close()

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
        """持久化一条请求 Trace 并返回全局唯一 trace_id（记录租户与发起用户）。"""
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        ver_int = None if verified is None else (1 if verified else 0)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO request_traces (
                    trace_id, tenant_id, owner_user_id, created_at, endpoint, provider, model, cache_hit,
                    verified, retry_count, latency_ms, total_tokens,
                    input_summary, output_summary, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_id,
                    tenant_id,
                    owner_user_id,
                    now,
                    endpoint,
                    provider,
                    model,
                    1 if cache_hit else 0,
                    ver_int,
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
        """按时间倒序查询最近的审计 Trace 列表。"""
        with self._lock:
            if tenant_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM request_traces WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM request_traces ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_trace(r, include_detail=False) for r in rows]

    def get_trace(self, trace_id: str, *, tenant_id: str | None = None) -> TraceRecord | None:
        """按 trace_id 查询完整审计详情（用于 Bad Case 复盘）。"""
        with self._lock:
            if tenant_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM request_traces WHERE trace_id = ? AND tenant_id = ?",
                    (trace_id, tenant_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM request_traces WHERE trace_id = ?",
                    (trace_id,),
                ).fetchone()
        return self._row_to_trace(row, include_detail=True) if row else None

    @staticmethod
    def _row_to_trace(row: sqlite3.Row, *, include_detail: bool) -> TraceRecord:
        ver_raw = row["verified"]
        return TraceRecord(
            trace_id=row["trace_id"],
            created_at=row["created_at"],
            endpoint=row["endpoint"],
            provider=row["provider"],
            model=row["model"],
            cache_hit=bool(row["cache_hit"]),
            verified=None if ver_raw is None else bool(ver_raw),
            retry_count=int(row["retry_count"]),
            latency_ms=float(row["latency_ms"]),
            total_tokens=int(row["total_tokens"]),
            input_summary=row["input_summary"],
            output_summary=row["output_summary"],
            detail=json.loads(row["detail_json"]) if include_detail else {},
        )

    # ==================== 多轮会话记忆 + 预算裁剪 ====================

    def append_turn(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
    ) -> None:
        """向指定会话追加一轮记忆（带租户与归属隔离列）。"""
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, tenant_id, owner_user_id, role, content, now),
            )

    def get_turn_owner(self, session_id: str) -> dict[str, str] | None:
        """查询已有 conversation_turns 的归属租户与用户（防止无 chat_sessions 记录时跨用户读取/注入）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT tenant_id, owner_user_id FROM conversation_turns WHERE session_id = ? ORDER BY id ASC LIMIT 1",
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
        """长短期记忆分离与窗口裁剪：始终保留首条诊断锚点上下文（system_context），并严格按租户/归属隔离。"""
        where_parts = ["session_id = ?"]
        params: list[Any] = [session_id]
        if tenant_id is not None:
            where_parts.append("tenant_id = ?")
            params.append(tenant_id)
        if owner_user_id is not None and role != "platform_admin":
            where_parts.append("owner_user_id = ?")
            params.append(owner_user_id)
        where_sql = " AND ".join(where_parts)
        with self._lock:
            anchor_rows = self._conn.execute(
                f"SELECT role, content, created_at FROM conversation_turns WHERE {where_sql} AND role = 'system_context' ORDER BY id DESC LIMIT 1",
                tuple(params),
            ).fetchall()
            recent_rows = self._conn.execute(
                f"SELECT role, content, created_at FROM conversation_turns WHERE {where_sql} AND role != 'system_context' ORDER BY id DESC LIMIT ?",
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

    # ==================== V3 扩展：审批单 / 写幂等 / Outbox / 告警事故 ====================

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
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO approval_tickets (
                    thread_id, tenant_id, session_id, scenario_id, action_name, target_device, status,
                    approver, approval_token, payload_json, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    session_id=CASE WHEN approval_tickets.session_id = '' THEN excluded.session_id ELSE approval_tickets.session_id END,
                    status=excluded.status,
                    approver=COALESCE(excluded.approver, approval_tickets.approver),
                    approval_token=COALESCE(excluded.approval_token, approval_tickets.approval_token),
                    result_json=COALESCE(excluded.result_json, approval_tickets.result_json),
                    updated_at=excluded.updated_at
                WHERE approval_tickets.tenant_id = excluded.tenant_id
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
            if cur.rowcount == 0:
                raise PermissionError(
                    f"Approval ticket '{thread_id}' already finalized or belongs to another tenant."
                )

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
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE approval_tickets
                SET status = ?,
                    approver = COALESCE(?, approver),
                    updated_at = ?
                WHERE thread_id = ? AND tenant_id = ? AND status = 'PENDING'
                """,
                (new_status, approver, now, thread_id, tenant_id),
            )
            return cur.rowcount == 1

    def get_approval_ticket(
        self, thread_id: str, *, tenant_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            if tenant_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM approval_tickets WHERE thread_id = ? AND tenant_id = ?",
                    (thread_id, tenant_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM approval_tickets WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
        if not row:
            return None
        row_d = dict(row)
        return {
            "thread_id": row["thread_id"],
            "tenant_id": row_d.get("tenant_id", "default"),
            "session_id": row_d.get("session_id", ""),
            "scenario_id": row["scenario_id"],
            "action_name": row["action_name"],
            "target_device": row["target_device"],
            "status": row["status"],
            "approver": row["approver"],
            "payload": json.loads(row["payload_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_approval_tickets(
        self, limit: int = 30, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if tenant_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM approval_tickets WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM approval_tickets ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "thread_id": r["thread_id"],
                "tenant_id": dict(r).get("tenant_id", "default"),
                "session_id": dict(r).get("session_id", ""),
                "scenario_id": r["scenario_id"],
                "action_name": r["action_name"],
                "target_device": r["target_device"],
                "status": r["status"],
                "approver": r["approver"],
                "payload": json.loads(r["payload_json"]),
                "result": json.loads(r["result_json"]) if r["result_json"] else None,
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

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
        """原子占位认领幂等键（支持租户隔离与崩溃租约回收，防止死锁或并发双重执行）。"""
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
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO action_idempotency_keys (
                    idempotency_key, tenant_id, action_name, thread_id, target_device, result_json, locked_until, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
            if cur.rowcount == 1:
                return True
            cur_reclaim = self._conn.execute(
                """
                UPDATE action_idempotency_keys
                SET action_name = ?, thread_id = ?, target_device = ?, result_json = ?, locked_until = ?, created_at = ?
                WHERE idempotency_key = ? AND tenant_id = ?
                  AND result_json LIKE '%"__in_progress__": true%'
                  AND locked_until > 0 AND locked_until <= ?
                """,
                (
                    action_name,
                    thread_id,
                    target_device,
                    placeholder,
                    lease_until,
                    now,
                    idempotency_key,
                    tenant_id,
                    now_ts,
                ),
            )
            return cur_reclaim.rowcount == 1

    def release_idempotency_key(
        self,
        *,
        idempotency_key: str,
        tenant_id: str = "default",
    ) -> bool:
        """仅删除尚未完成的 __in_progress__ 占位幂等键，防止令牌验签失败导致该键永久卡死返回 409。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                DELETE FROM action_idempotency_keys
                WHERE idempotency_key = ? AND tenant_id = ?
                  AND result_json LIKE '%"__in_progress__": true%'
                """,
                (idempotency_key, tenant_id),
            )
            return cur.rowcount > 0

    def get_idempotency_result(
        self,
        idempotency_key: str,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            if tenant_id is not None:
                row = self._conn.execute(
                    "SELECT result_json FROM action_idempotency_keys WHERE idempotency_key = ? AND tenant_id = ?",
                    (idempotency_key, tenant_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT result_json FROM action_idempotency_keys WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
        if not row:
            return None
        parsed = json.loads(row["result_json"])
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
        res_json = json.dumps(result, ensure_ascii=False)
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO action_idempotency_keys (
                    idempotency_key, tenant_id, action_name, thread_id, target_device, result_json, locked_until, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (idempotency_key, tenant_id, action_name, thread_id, target_device, res_json, now),
            )
            if cur.rowcount == 0:
                self._conn.execute(
                    """
                    UPDATE action_idempotency_keys
                    SET result_json = ?, locked_until = 0
                    WHERE idempotency_key = ? AND tenant_id = ? AND result_json LIKE '%"__in_progress__": true%'
                    """,
                    (res_json, idempotency_key, tenant_id),
                )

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
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO ingest_jobs (
                    job_id, tenant_id, filename, file_path, doc_type, security_level,
                    allowed_depts_json, status, retry_count, chunk_count,
                    error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'QUEUED', 0, 0, NULL, ?, ?)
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
            self._conn.execute(
                """
                INSERT INTO outbox_events (
                    event_id, tenant_id, topic, partition_key, payload_json, published, locked_until, attempts, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?)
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
        """原子认领入库任务（QUEUED/RETRYING 或 PROCESSING 租约过期 -> PROCESSING），避免并发删写且支持崩溃自愈。"""
        now = datetime.now(UTC).isoformat()
        now_ts = time.time()
        lease_until = now_ts + max(30.0, float(lease_sec))
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE ingest_jobs
                SET status = 'PROCESSING', lease_until = ?, updated_at = ?
                WHERE job_id = ?
                  AND (
                      status IN ('QUEUED', 'RETRYING')
                      OR (status = 'PROCESSING' AND lease_until > 0 AND lease_until <= ?)
                  )
                """,
                (lease_until, now, job_id, now_ts),
            )
            return cur.rowcount == 1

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
        with self._lock:
            self._conn.execute(
                """
                UPDATE ingest_jobs
                SET status = ?,
                    retry_count = COALESCE(?, retry_count),
                    chunk_count = COALESCE(?, chunk_count),
                    error_message = COALESCE(?, error_message),
                    lease_until = COALESCE(?, lease_until),
                    updated_at = ?
                WHERE job_id = ?
                  AND (status != 'COMPLETED' OR ? = 'COMPLETED')
                """,
                (status, retry_count, chunk_count, error_message, clear_lease, now, job_id, status),
            )
            self._conn.commit()

    def get_ingest_job(self, job_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            if tenant_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM ingest_jobs WHERE job_id = ? AND tenant_id = ?",
                    (job_id, tenant_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM ingest_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
        if not row:
            return None
        row_dict = dict(row)
        return {
            "job_id": row_dict["job_id"],
            "tenant_id": row_dict.get("tenant_id") or "default",
            "filename": row["filename"],
            "file_path": row["file_path"],
            "doc_type": row["doc_type"],
            "security_level": int(row["security_level"]),
            "allowed_depts": json.loads(row["allowed_depts_json"]),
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
        """原子租约认领未发布 Outbox 事件（带重试上限与过期租约回收，防多副本重复发布与队头阻塞）。"""
        now_ts = time.time()
        lease_until = now_ts + max(5.0, float(lock_ttl_sec))
        with self._lock, self._conn:
            rows = self._conn.execute(
                """
                SELECT * FROM outbox_events
                WHERE published = 0
                  AND COALESCE(locked_until, 0) <= ?
                  AND COALESCE(attempts, 0) < ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (now_ts, max_attempts, limit),
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            if ids:
                ph = ",".join("?" for _ in ids)
                self._conn.execute(
                    f"UPDATE outbox_events SET locked_until = ?, attempts = COALESCE(attempts, 0) + 1 WHERE id IN ({ph})",
                    (lease_until, *ids),
                )
        return [
            {
                "id": int(r["id"]),
                "event_id": r["event_id"],
                "topic": r["topic"],
                "partition_key": r["partition_key"],
                "payload": json.loads(r["payload_json"]),
                "attempts": int(dict(r).get("attempts") or 0) + 1,
            }
            for r in rows
        ]

    def mark_outbox_published(self, event_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                "UPDATE outbox_events SET published = 1, published_at = ?, locked_until = 0 WHERE event_id = ?",
                (now, event_id),
            )
            self._conn.commit()

    def release_outbox_lock(self, event_id: str, *, backoff_sec: float = 5.0) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE outbox_events SET locked_until = ? WHERE event_id = ? AND published = 0",
                (time.time() + max(0.0, backoff_sec), event_id),
            )
            self._conn.commit()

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
        """幂等落盘告警风暴聚合事故单（重复 incident_id 静默忽略，带 tenant_id 隔离）。"""
        now = datetime.now(UTC).isoformat()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO incident_records (
                    incident_id, tenant_id, board_id, primary_device, primary_alarm_code,
                    raw_event_count, unique_cluster_count, noise_reduction_pct,
                    status, diagnosis_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            self._conn.commit()
            return cur.rowcount > 0

    def list_incidents(
        self, limit: int = 50, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if tenant_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM incident_records WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM incident_records ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "incident_id": r["incident_id"],
                "tenant_id": dict(r).get("tenant_id") or "default",
                "board_id": r["board_id"],
                "primary_device": r["primary_device"],
                "primary_alarm_code": r["primary_alarm_code"],
                "raw_event_count": int(r["raw_event_count"]),
                "unique_cluster_count": int(r["unique_cluster_count"]),
                "noise_reduction_pct": float(r["noise_reduction_pct"]),
                "status": r["status"],
                "diagnosis": json.loads(r["diagnosis_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def list_ingest_jobs(
        self, limit: int = 50, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if tenant_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM ingest_jobs WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM ingest_jobs ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "job_id": r["job_id"],
                "tenant_id": dict(r).get("tenant_id") or "default",
                "filename": r["filename"],
                "doc_type": r["doc_type"],
                "security_level": int(r["security_level"]),
                "allowed_depts": json.loads(r["allowed_depts_json"]),
                "status": r["status"],
                "retry_count": int(r["retry_count"]),
                "chunk_count": int(r["chunk_count"]),
                "error_message": r["error_message"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
