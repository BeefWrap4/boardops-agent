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
                    idempotency_key TEXT PRIMARY KEY,
                    action_name TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    target_device TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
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
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    blocks_json TEXT NOT NULL DEFAULT '[]',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, id);
                """
            )
            self._conn.commit()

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
    ) -> str:
        """持久化一条请求 Trace 并返回全局唯一 trace_id。"""
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        ver_int = None if verified is None else (1 if verified else 0)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO request_traces (
                    trace_id, created_at, endpoint, provider, model, cache_hit,
                    verified, retry_count, latency_ms, total_tokens,
                    input_summary, output_summary, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_id,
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
            self._conn.commit()
        return trace_id

    def list_recent_traces(self, limit: int = 20) -> list[TraceRecord]:
        """按时间倒序查询最近的审计 Trace 列表。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM request_traces ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_trace(r, include_detail=False) for r in rows]

    def get_trace(self, trace_id: str) -> TraceRecord | None:
        """按 trace_id 查询完整审计详情（用于 Bad Case 复盘）。"""
        with self._lock:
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

    def append_turn(self, session_id: str, role: str, content: str) -> None:
        """向指定会话追加一轮记忆（如初始诊断上下文或用户追问/助手回答）。"""
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversation_turns (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, content, now),
            )
            self._conn.commit()

    def get_trimmed_history(
        self,
        session_id: str,
        *,
        max_chars: int = 3200,
        max_recent_turns: int = 8,
    ) -> list[MemoryTurn]:
        """长短期记忆分离与窗口裁剪：始终保留首条诊断锚点上下文（system_context），对其余历史按预算从新到旧保留。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content, created_at FROM conversation_turns WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()

        turns = [
            MemoryTurn(role=r["role"], content=r["content"], created_at=r["created_at"])
            for r in rows
        ]
        if not turns:
            return []

        # 长期锚点：始终保留该会话绑定的初始硬件诊断摘要（system_context）
        anchors = [t for t in turns if t.role == "system_context"][-1:]
        dialog = [t for t in turns if t.role != "system_context"]

        budget = max_chars - sum(len(a.content) for a in anchors)
        kept_dialog: list[MemoryTurn] = []
        used = 0
        for t in reversed(dialog[-max_recent_turns:]):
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
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO approval_tickets (
                    thread_id, scenario_id, action_name, target_device, status,
                    approver, approval_token, payload_json, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    status=excluded.status,
                    approver=COALESCE(excluded.approver, approval_tickets.approver),
                    approval_token=COALESCE(excluded.approval_token, approval_tickets.approval_token),
                    result_json=COALESCE(excluded.result_json, approval_tickets.result_json),
                    updated_at=excluded.updated_at
                """,
                (
                    thread_id,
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
            self._conn.commit()

    def get_approval_ticket(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approval_tickets WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "thread_id": row["thread_id"],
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

    def list_approval_tickets(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM approval_tickets ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "thread_id": r["thread_id"],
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

    def get_idempotency_result(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT result_json FROM action_idempotency_keys WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return json.loads(row["result_json"]) if row else None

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
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO action_idempotency_keys (
                    idempotency_key, action_name, thread_id, target_device, result_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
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
            self._conn.commit()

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
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ingest_jobs (
                    job_id, filename, file_path, doc_type, security_level,
                    allowed_depts_json, status, retry_count, chunk_count,
                    error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', 0, 0, NULL, ?, ?)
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
            self._conn.execute(
                """
                INSERT INTO outbox_events (
                    event_id, topic, partition_key, payload_json, published, created_at
                ) VALUES (?, ?, ?, ?, 0, ?)
                """,
                (
                    event_id,
                    topic,
                    filename,
                    json.dumps(event_payload, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()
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
        with self._lock:
            self._conn.execute(
                """
                UPDATE ingest_jobs
                SET status = ?,
                    retry_count = COALESCE(?, retry_count),
                    chunk_count = COALESCE(?, chunk_count),
                    error_message = COALESCE(?, error_message),
                    updated_at = ?
                WHERE job_id = ?
                """,
                (status, retry_count, chunk_count, error_message, now, job_id),
            )
            self._conn.commit()

    def get_ingest_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ingest_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "job_id": row["job_id"],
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

    def fetch_unpublished_outbox(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM outbox_events WHERE published = 0 ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "event_id": r["event_id"],
                "topic": r["topic"],
                "partition_key": r["partition_key"],
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]

    def mark_outbox_published(self, event_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                "UPDATE outbox_events SET published = 1, published_at = ? WHERE event_id = ?",
                (now, event_id),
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
    ) -> bool:
        """幂等落盘告警风暴聚合事故单（重复 incident_id 静默忽略，返回是否为新建记录）。"""
        now = datetime.now(UTC).isoformat()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO incident_records (
                    incident_id, board_id, primary_device, primary_alarm_code,
                    raw_event_count, unique_cluster_count, noise_reduction_pct,
                    status, diagnosis_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            self._conn.commit()
            return cur.rowcount > 0

    def list_incidents(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM incident_records ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "incident_id": r["incident_id"],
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

    def list_ingest_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ingest_jobs ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "job_id": r["job_id"],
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
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, title, enabled_plugins_json, model_provider, model_name,
                    acl_json, summary_text, message_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    title = CASE WHEN chat_sessions.title = '新对话' AND excluded.title != '新对话'
                                 THEN excluded.title ELSE chat_sessions.title END,
                    enabled_plugins_json = excluded.enabled_plugins_json,
                    model_provider = excluded.model_provider,
                    model_name = excluded.model_name,
                    acl_json = excluded.acl_json,
                    summary_text = COALESCE(?, chat_sessions.summary_text),
                    updated_at = excluded.updated_at
                """,
                (
                    session_id,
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
            self._conn.commit()
        return self.get_chat_session(session_id) or {"session_id": session_id, "title": title}

    def get_chat_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if not r:
            return None
        return {
            "session_id": r["session_id"],
            "title": r["title"],
            "enabled_plugins": json.loads(r["enabled_plugins_json"]),
            "model_provider": r["model_provider"],
            "model_name": r["model_name"],
            "acl": json.loads(r["acl_json"]),
            "summary_text": r["summary_text"],
            "message_count": int(r["message_count"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def list_chat_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chat_sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "session_id": r["session_id"],
                "title": r["title"],
                "enabled_plugins": json.loads(r["enabled_plugins_json"]),
                "model_provider": r["model_provider"],
                "model_name": r["model_name"],
                "acl": json.loads(r["acl_json"]),
                "summary_text": r["summary_text"],
                "message_count": int(r["message_count"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def delete_chat_session(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM chat_sessions WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM conversation_turns WHERE session_id = ?", (session_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def append_chat_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        blocks: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO chat_messages (session_id, role, content, blocks_json, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    role,
                    content,
                    json.dumps(blocks or [], ensure_ascii=False),
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def list_chat_messages(self, session_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY id ASC LIMIT ?",
                (session_id, limit),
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

    def compact_chat_session(self, session_id: str, summary_text: str) -> dict[str, Any]:
        """一键压缩会话上下文：清理冗长历史轮次并写入新的浓缩锚点（保留前端完整聊天记录可见）。"""
        now = datetime.now(UTC).isoformat()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM conversation_turns WHERE session_id = ?",
                (session_id,),
            )
            self._conn.execute(
                "INSERT INTO conversation_turns (session_id, role, content, created_at) VALUES (?, 'system_context', ?, ?)",
                (session_id, summary_text, now),
            )
            self._conn.execute(
                "UPDATE chat_sessions SET summary_text = ?, updated_at = ? WHERE session_id = ?",
                (summary_text, now, session_id),
            )
            self._conn.commit()
            return {
                "session_id": session_id,
                "compacted_turns_removed": cur.rowcount,
                "summary_chars": len(summary_text),
                "summary_text": summary_text,
            }

    def get_ops_overview_stats(self) -> dict[str, Any]:
        """汇总只读可观测性监控后台所需的全链路聚合指标。"""
        with self._lock:
            traces = self._conn.execute(
                "SELECT endpoint, cache_hit, verified, retry_count, latency_ms, total_tokens FROM request_traces"
            ).fetchall()
            approvals = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM approval_tickets GROUP BY status"
            ).fetchall()
            incidents = self._conn.execute(
                "SELECT COUNT(*) AS cnt, AVG(noise_reduction_pct) AS avg_nr, SUM(raw_event_count) AS raw_sum FROM incident_records"
            ).fetchone()
            ingests = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM ingest_jobs GROUP BY status"
            ).fetchall()
            sess_cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM chat_sessions").fetchone()

        total_req = len(traces)
        cache_hits = sum(1 for r in traces if r["cache_hit"])
        ver_rows = [r for r in traces if r["verified"] is not None]
        ver_pass = sum(1 for r in ver_rows if r["verified"])
        lats = sorted(float(r["latency_ms"]) for r in traces)
        p95_ms = round(lats[int(0.95 * (len(lats) - 1))], 2) if lats else 0.0
        avg_ms = round(sum(lats) / len(lats), 2) if lats else 0.0

        return {
            "total_requests": total_req,
            "cache_hits": cache_hits,
            "cache_hit_rate_pct": round(cache_hits / total_req * 100.0, 1) if total_req else 0.0,
            "verified_total": len(ver_rows),
            "verifier_pass_rate_pct": round(ver_pass / len(ver_rows) * 100.0, 1) if ver_rows else 100.0,
            "avg_latency_ms": avg_ms,
            "p95_latency_ms": p95_ms,
            "total_tokens": sum(int(r["total_tokens"] or 0) for r in traces),
            "approvals_by_status": {r["status"]: int(r["cnt"]) for r in approvals},
            "incidents_count": int(incidents["cnt"] or 0) if incidents else 0,
            "incidents_raw_events": int(incidents["raw_sum"] or 0) if incidents else 0,
            "incidents_avg_noise_reduction_pct": round(float(incidents["avg_nr"] or 0.0), 2) if incidents else 0.0,
            "ingest_jobs_by_status": {r["status"]: int(r["cnt"]) for r in ingests},
            "active_sessions": int(sess_cnt["cnt"] or 0) if sess_cnt else 0,
        }
