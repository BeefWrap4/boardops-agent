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

from pydantic import BaseModel, Field


class TraceRecord(BaseModel):
    """单次请求的持久化审计记录。"""

    trace_id: str
    created_at: str
    endpoint: str
    provider: str
    model: str
    cache_hit: bool = False
    verified: bool | None = None
    retry_count: int = 0
    latency_ms: float
    total_tokens: int = 0
    input_summary: str
    output_summary: str
    detail: dict[str, Any] = Field(default_factory=dict)


class MemoryTurn(BaseModel):
    """单轮会话记忆记录。"""

    role: str  # "user" | "assistant" | "system_context"
    content: str
    created_at: str


class TraceAndMemoryStore:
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
                """
            )
            # 兼容既有 SQLite 文件：补齐多租户、归属隔离、租约过期与 Outbox 原子认领列
            for tbl in ("chat_sessions", "chat_messages", "conversation_turns", "request_traces"):
                cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if "tenant_id" not in cols:
                    self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
                if "owner_user_id" not in cols:
                    self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT 'u_oncall'")
            for tbl in ("approval_tickets", "incident_records", "ingest_jobs", "action_idempotency_keys"):
                cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if "tenant_id" not in cols:
                    self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            appr_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(approval_tickets)").fetchall()}
            if "session_id" not in appr_cols:
                self._conn.execute("ALTER TABLE approval_tickets ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
            idem_info = self._conn.execute("PRAGMA table_info(action_idempotency_keys)").fetchall()
            idem_cols = {r["name"] for r in idem_info}
            if "locked_until" not in idem_cols:
                self._conn.execute("ALTER TABLE action_idempotency_keys ADD COLUMN locked_until REAL NOT NULL DEFAULT 0")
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
                self._conn.execute("ALTER TABLE action_idempotency_keys_v2 RENAME TO action_idempotency_keys")
            ing_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(ingest_jobs)").fetchall()}
            if "lease_until" not in ing_cols:
                self._conn.execute("ALTER TABLE ingest_jobs ADD COLUMN lease_until REAL NOT NULL DEFAULT 0")
            cs_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(chat_sessions)").fetchall()}
            if "tainted" not in cs_cols:
                self._conn.execute("ALTER TABLE chat_sessions ADD COLUMN tainted INTEGER NOT NULL DEFAULT 0")
            if "pinned" not in cs_cols:
                self._conn.execute("ALTER TABLE chat_sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            outbox_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(outbox_events)").fetchall()}
            if "tenant_id" not in outbox_cols:
                self._conn.execute("ALTER TABLE outbox_events ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            if "locked_until" not in outbox_cols:
                self._conn.execute("ALTER TABLE outbox_events ADD COLUMN locked_until REAL DEFAULT 0")
            if "attempts" not in outbox_cols:
                self._conn.execute("ALTER TABLE outbox_events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()

    def get_kb_version(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT version FROM kb_metadata WHERE meta_key = 'global_kb_version'").fetchone()
            return int(row["version"]) if row else 1

    def bump_kb_version(self) -> int:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT version FROM kb_metadata WHERE meta_key = 'global_kb_version'").fetchone()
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

    def list_recent_traces(self, limit: int = 20, *, tenant_id: str | None = None) -> list[TraceRecord]:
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

    def get_approval_ticket(self, thread_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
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

    def list_approval_tickets(self, limit: int = 30, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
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
                (idempotency_key, tenant_id, action_name, thread_id, target_device, placeholder, lease_until, now),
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
                (action_name, thread_id, target_device, placeholder, lease_until, now, idempotency_key, tenant_id, now_ts),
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
        return {"job_id": job_id, "event_id": event_id, "tenant_id": tenant_id, "status": "QUEUED", "filename": filename}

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

    def list_incidents(self, limit: int = 50, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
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

    def list_ingest_jobs(self, limit: int = 50, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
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
        role: str | None = None,
    ) -> dict[str, Any]:
        _ = role
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, tenant_id, owner_user_id, title, enabled_plugins_json,
                    model_provider, model_name, acl_json, summary_text, message_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    title = CASE WHEN chat_sessions.title = '新对话' AND excluded.title != '新对话'
                                 THEN excluded.title ELSE chat_sessions.title END,
                    enabled_plugins_json = excluded.enabled_plugins_json,
                    model_provider = excluded.model_provider,
                    model_name = excluded.model_name,
                    acl_json = excluded.acl_json,
                    summary_text = COALESCE(?, chat_sessions.summary_text),
                    updated_at = excluded.updated_at
                WHERE chat_sessions.tenant_id = excluded.tenant_id
                  AND (chat_sessions.owner_user_id = excluded.owner_user_id OR ? = 'platform_admin')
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
                    role or "viewer",
                ),
            )
            if cur.rowcount == 0:
                raise PermissionError(f"Chat session '{session_id}' belongs to another user or tenant.")
        return (
            self.get_chat_session(session_id, tenant_id=tenant_id, owner_user_id=owner_user_id, role=role)
            or {"session_id": session_id, "tenant_id": tenant_id, "owner_user_id": owner_user_id, "title": title}
        )

    @staticmethod
    def _row_to_session(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "session_id": r["session_id"],
            "tenant_id": r["tenant_id"],
            "owner_user_id": r["owner_user_id"],
            "title": r["title"],
            "enabled_plugins": json.loads(r["enabled_plugins_json"]),
            "model_provider": r["model_provider"],
            "model_name": r["model_name"],
            "acl": json.loads(r["acl_json"]),
            "summary_text": r["summary_text"],
            "message_count": int(r["message_count"]),
            "tainted": bool(r["tainted"]) if "tainted" in r.keys() else False,  # noqa: SIM118
            "pinned": bool(r["pinned"]) if "pinned" in r.keys() else False,  # noqa: SIM118
            "pending_approval_count": int(r["pending_approval_count"]) if "pending_approval_count" in r.keys() else 0,  # noqa: SIM118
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
        role: str | None = None,
    ) -> None:
        _ = (owner_user_id, role)
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE chat_sessions SET tainted = ?, updated_at = ? WHERE session_id = ? AND tenant_id = ?",
                (1 if tainted else 0, now, session_id, tenant_id),
            )

    def get_chat_session(
        self,
        session_id: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if not r:
            return None
        if tenant_id is not None and r["tenant_id"] != tenant_id:
            return None
        if owner_user_id is not None and role != "platform_admin" and r["owner_user_id"] != owner_user_id:
            return None
        return self._row_to_session(r)

    def list_chat_sessions(
        self,
        limit: int = 50,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if owner_user_id is not None and role != "platform_admin":
            clauses.append("owner_user_id = ?")
            params.append(owner_user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT s.*,
                       (
                           SELECT COUNT(*)
                           FROM tool_approval_checkpoints c
                           WHERE c.session_id = s.session_id
                             AND c.tenant_id = s.tenant_id
                             AND c.status = 'pending'
                       ) AS pending_approval_count
                FROM chat_sessions s
                {where.replace('tenant_id', 's.tenant_id').replace('owner_user_id', 's.owner_user_id')}
                ORDER BY COALESCE(s.pinned, 0) DESC, s.updated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._row_to_session(r) for r in rows]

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
        sets: list[str] = []
        vals: list[Any] = []
        if title is not None:
            sets.append("title = ?")
            vals.append(title.strip()[:80])
        if pinned is not None:
            sets.append("pinned = ?")
            vals.append(1 if pinned else 0)
        if not sets:
            return existing
        if title is not None:
            sets.append("updated_at = ?")
            vals.append(datetime.now(UTC).isoformat())
        vals.extend([session_id, existing["tenant_id"]])
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE chat_sessions SET {', '.join(sets)} WHERE session_id = ? AND tenant_id = ?",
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
        clauses = ["session_id = ?", "status = 'pending'"]
        params: list[Any] = [session_id]
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if owner_user_id is not None and role not in ("platform_admin", "oncall_admin"):
            clauses.append("owner_user_id = ?")
            params.append(owner_user_id)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tool_approval_checkpoints WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT 5",
                tuple(params),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "checkpoint_id": r["checkpoint_id"],
                    "thread_id": r["checkpoint_id"],
                    "session_id": r["session_id"],
                    "plugin": r["plugin"],
                    "action_name": r["tool_name"],
                    "tool_name": r["tool_name"],
                    "arguments": json.loads(r["arguments_json"] or "{}"),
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
        clean_title = title.strip()[:80]
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE chat_sessions SET title = ?, updated_at = ? WHERE session_id = ? AND tenant_id = ?",
                (clean_title, now, session_id, existing["tenant_id"]),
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
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM chat_sessions WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM conversation_turns WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM session_events WHERE session_id = ?", (session_id,))
            return cur.rowcount > 0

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
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO chat_messages (session_id, tenant_id, owner_user_id, role, content, blocks_json, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
            )
            self._conn.execute(
                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = ? WHERE session_id = ? AND tenant_id = ? AND owner_user_id = ?",
                (now, session_id, tenant_id, owner_user_id),
            )
            return int(cur.lastrowid or 0)

    def list_chat_messages(
        self,
        session_id: str,
        limit: int = 100,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        where_parts = ["session_id = ?"]
        params: list[Any] = [session_id]
        if tenant_id is not None:
            where_parts.append("tenant_id = ?")
            params.append(tenant_id)
        if owner_user_id is not None and role != "platform_admin":
            where_parts.append("owner_user_id = ?")
            params.append(owner_user_id)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM chat_messages WHERE {' AND '.join(where_parts)} ORDER BY id ASC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"],
                "blocks": json.loads(r["blocks_json"]),
                "meta": json.loads(r["meta_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def compact_chat_session(
        self,
        session_id: str,
        summary_text: str,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any]:
        """一键压缩会话上下文：清理冗长历史轮次并写入保留归属隔离的浓缩锚点。"""
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            sess = self._conn.execute(
                "SELECT tenant_id, owner_user_id FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            eff_tid = tenant_id or (str(sess["tenant_id"]) if sess else "default")
            eff_uid = owner_user_id or (str(sess["owner_user_id"]) if sess else "u_oncall")
            cur = self._conn.execute(
                "DELETE FROM conversation_turns WHERE session_id = ? AND tenant_id = ?",
                (session_id, eff_tid),
            )
            self._conn.execute(
                "INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at) VALUES (?, ?, ?, 'system_context', ?, ?)",
                (session_id, eff_tid, eff_uid, summary_text, now),
            )
            self._conn.execute(
                "UPDATE chat_sessions SET summary_text = ?, updated_at = ? WHERE session_id = ? AND tenant_id = ?",
                (summary_text, now, session_id, eff_tid),
            )
            return {
                "session_id": session_id,
                "compacted_turns_removed": cur.rowcount,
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
        role: str | None = None,
    ) -> int:
        """追加式写入会话事件账本（turn/start、tool/call、assistant/attempt、approval/* 等），永不覆盖历史。"""
        _ = role
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO session_events (session_id, tenant_id, owner_user_id, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    tenant_id,
                    owner_user_id,
                    str(event_type),
                    json.dumps(payload or {}, ensure_ascii=False, default=str),
                    now,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_session_events(
        self,
        session_id: str,
        limit: int = 200,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        where_parts = ["session_id = ?"]
        params: list[Any] = [session_id]
        if tenant_id is not None:
            where_parts.append("tenant_id = ?")
            params.append(tenant_id)
        if owner_user_id is not None and role != "platform_admin":
            where_parts.append("owner_user_id = ?")
            params.append(owner_user_id)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM session_events WHERE {' AND '.join(where_parts)} ORDER BY seq ASC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "session_id": r["session_id"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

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
        """从已有会话分叉创建新会话（严格归属隔离，克隆消息前缀、对话轮次与事件账本并记录 session/forked）。"""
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
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, title, enabled_plugins_json, model_provider, model_name,
                    acl_json, summary_text, message_count, tenant_id, owner_user_id, tainted, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    1 if src.get("tainted") else 0,
                    now,
                    now,
                ),
            )
            for m in src_msgs:
                self._conn.execute(
                    """
                    INSERT INTO chat_messages (session_id, tenant_id, owner_user_id, role, content, blocks_json, meta_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
                    self._conn.execute(
                        """
                        INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (new_sid, tenant_id, eff_owner, m["role"], str(m["content"])[:2000], m.get("created_at") or now),
                    )
            for ev in src_events:
                self._conn.execute(
                    """
                    INSERT INTO session_events (session_id, tenant_id, owner_user_id, event_type, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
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
            self._conn.execute(
                """
                INSERT INTO session_events (session_id, tenant_id, owner_user_id, event_type, payload_json, created_at)
                VALUES (?, ?, ?, 'session/forked', ?, ?)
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
        """读取用户级持久化插件默认开关、细粒度禁用工具与参数配置（含 revision 版本号）。"""
        _ = role
        from boardops.harness.plugin_settings import (
            normalize_disabled_tools,
            normalize_plugin_configs,
        )

        with self._lock:
            row = self._conn.execute(
                """
                SELECT default_enabled_plugins_json, disabled_tools_json, plugin_configs_json, revision, updated_at
                FROM user_plugin_settings
                WHERE tenant_id = ? AND owner_user_id = ?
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
        raw_enabled = json.loads(row["default_enabled_plugins_json"]) if row["default_enabled_plugins_json"] is not None else None
        raw_disabled = json.loads(row["disabled_tools_json"] or "[]")
        raw_cfgs = json.loads(row["plugin_configs_json"] or "{}")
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
        """保存用户级插件默认开关与配置参数，支持 revision 乐观锁防止并发写覆盖。"""
        _ = role
        from boardops.harness.plugin_settings import (
            normalize_disabled_tools,
            normalize_plugin_configs,
        )

        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute(
                """
                SELECT default_enabled_plugins_json, disabled_tools_json, plugin_configs_json, revision
                FROM user_plugin_settings
                WHERE tenant_id = ? AND owner_user_id = ?
                """,
                (tenant_id, owner_user_id),
            ).fetchone()
            cur_rev = int(row["revision"]) if row else 0
            if expected_revision is not None and int(expected_revision) != cur_rev:
                raise ValueError(f"REVISION_CONFLICT:{cur_rev}")

            cur_enabled = (
                json.loads(row["default_enabled_plugins_json"])
                if row and row["default_enabled_plugins_json"] is not None
                else None
            )
            cur_disabled = json.loads(row["disabled_tools_json"] or "[]") if row else []
            cur_cfgs = normalize_plugin_configs(json.loads(row["plugin_configs_json"] or "{}") if row else None)

            next_enabled = (
                ([str(x) for x in default_enabled_plugins] if isinstance(default_enabled_plugins, list) else None)
                if update_default_enabled
                else cur_enabled
            )
            next_disabled = normalize_disabled_tools(disabled_tools) if disabled_tools is not None else normalize_disabled_tools(cur_disabled)
            next_cfgs = normalize_plugin_configs(plugin_configs, base=cur_cfgs) if plugin_configs is not None else cur_cfgs
            next_rev = cur_rev + 1

            self._conn.execute(
                """
                INSERT INTO user_plugin_settings (
                    tenant_id, owner_user_id, default_enabled_plugins_json, disabled_tools_json,
                    plugin_configs_json, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, owner_user_id) DO UPDATE SET
                    default_enabled_plugins_json=excluded.default_enabled_plugins_json,
                    disabled_tools_json=excluded.disabled_tools_json,
                    plugin_configs_json=excluded.plugin_configs_json,
                    revision=excluded.revision,
                    updated_at=excluded.updated_at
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
                    json.dumps(["*"] if allowed_models is None else allowed_models, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()
        return self.get_tenant(tenant_id) or {"tenant_id": tenant_id, "name": name}

    def get_tenant(self, tenant_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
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
            "quota_daily_tokens": int(r["quota_daily_tokens"]) if r["quota_daily_tokens"] is not None else None,
            "is_active": bool(r["is_active"]),
            "created_at": r["created_at"],
            "last_login_at": r["last_login_at"],
        }
        if include_hash:
            d["password_hash"] = r["password_hash"]
        return d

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
            self._conn.execute("UPDATE users SET last_login_at = ? WHERE user_id = ?", (now, user_id))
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
            r = self._conn.execute("SELECT * FROM api_keys WHERE key_hash = ?", (key_hash,)).fetchone()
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

    def list_api_keys(self, *, tenant_id: str = "default", user_id: str | None = None) -> list[dict[str, Any]]:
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
            self._conn.execute("UPDATE api_keys SET last_used_at = ? WHERE key_id = ?", (now, key_id))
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
                (aid, actor_user_id, tenant_id, action, target_id, json.dumps(detail or {}, ensure_ascii=False), now),
            )
            self._conn.commit()
        return aid

    def list_iam_audit_logs(self, *, tenant_id: str = "default", limit: int = 50) -> list[dict[str, Any]]:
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
        if owner_user_id is not None and role not in {"platform_admin", "oncall_admin"} and r["owner_user_id"] != owner_user_id:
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

    def list_tool_checkpoints(self, limit: int = 50, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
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
                raise PermissionError(f"Runtime MCP server '{server_id}' belongs to another owner or tenant.")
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

    def list_message_feedback(self, *, limit: int = 200, tenant_id: str | None = None) -> list[dict[str, Any]]:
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
        }
