"""PostgreSQL 16 分布式存储与 LangGraph PostgresSaver Checkpointer 工厂。

职责：
1. 承接多实例无状态 API 的共享状态：Trace 审计、会话记忆、人工审批工单、高危写操作幂等表、
   Outbox 事务发件箱、实时告警事故表；
2. 提供官方 `langgraph.checkpoint.postgres.PostgresSaver` 持久化 Checkpointer，使 LangGraph
   `interrupt()` 挂起状态在容器重启或跨副本调度后仍能零丢状态恢复执行。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from boardops.config import Settings, get_settings
from boardops.ops.trace_store import MemoryTurn, TraceAndMemoryStore, TraceRecord


class PostgresTraceStore:
    """基于 psycopg3 ConnectionPool 的 PostgreSQL 16 分布式业务存储（与 SQLite 接口完全兼容）。"""

    def __init__(self, dsn: str, *, max_pool_size: int = 10) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        self.dsn = dsn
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
            "CREATE INDEX IF NOT EXISTS idx_pg_chat_sessions_updated ON chat_sessions(updated_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id BIGSERIAL PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                blocks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                meta_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_pg_chat_messages_session ON chat_messages(session_id, id)",
        ]
        with self._pool.connection() as conn:
            for stmt in ddl_statements:
                conn.execute(stmt)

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
    ) -> str:
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO request_traces (
                    trace_id, created_at, endpoint, provider, model, cache_hit,
                    verified, retry_count, latency_ms, total_tokens,
                    input_summary, output_summary, detail_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    trace_id,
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

    def list_recent_traces(self, limit: int = 20) -> list[TraceRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM request_traces ORDER BY created_at DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [self._row_to_trace(r, include_detail=False) for r in rows]

    def get_trace(self, trace_id: str) -> TraceRecord | None:
        with self._pool.connection() as conn:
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

    def append_turn(self, session_id: str, role: str, content: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO conversation_turns (session_id, role, content, created_at) VALUES (%s, %s, %s, %s)",
                (session_id, role, content, now),
            )

    def get_trimmed_history(
        self,
        session_id: str,
        *,
        max_chars: int = 3200,
        max_recent_turns: int = 8,
    ) -> list[MemoryTurn]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT role, content, created_at FROM conversation_turns WHERE session_id = %s ORDER BY id ASC",
                (session_id,),
            ).fetchall()

        turns = [
            MemoryTurn(role=r["role"], content=r["content"], created_at=r["created_at"])
            for r in rows
        ]
        if not turns:
            return []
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
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO approval_tickets (
                    thread_id, scenario_id, action_name, target_device, status,
                    approver, approval_token, payload_json, result_json, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                ON CONFLICT(thread_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    approver = COALESCE(EXCLUDED.approver, approval_tickets.approver),
                    approval_token = COALESCE(EXCLUDED.approval_token, approval_tickets.approval_token),
                    result_json = COALESCE(EXCLUDED.result_json, approval_tickets.result_json),
                    updated_at = EXCLUDED.updated_at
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

    def get_approval_ticket(self, thread_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT * FROM approval_tickets WHERE thread_id = %s",
                (thread_id,),
            ).fetchone()
        if not row:
            return None
        return self._decode_ticket_row(row)

    def list_approval_tickets(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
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

    def get_idempotency_result(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT result_json FROM action_idempotency_keys WHERE idempotency_key = %s",
                (idempotency_key,),
            ).fetchone()
        if not row:
            return None
        val = row["result_json"]
        return json.loads(val) if isinstance(val, str) else dict(val)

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
                ON CONFLICT(idempotency_key) DO NOTHING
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
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM outbox_events WHERE published = FALSE ORDER BY id ASC LIMIT %s",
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
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, title, enabled_plugins_json, model_provider, model_name,
                    acl_json, summary_text, message_count, created_at, updated_at
                ) VALUES (%s, %s, %s::jsonb, %s, %s, %s::jsonb, %s, 0, %s, %s)
                ON CONFLICT(session_id) DO UPDATE SET
                    title = CASE WHEN chat_sessions.title = '新对话' AND EXCLUDED.title != '新对话'
                                 THEN EXCLUDED.title ELSE chat_sessions.title END,
                    enabled_plugins_json = EXCLUDED.enabled_plugins_json,
                    model_provider = EXCLUDED.model_provider,
                    model_name = EXCLUDED.model_name,
                    acl_json = EXCLUDED.acl_json,
                    summary_text = COALESCE(%s, chat_sessions.summary_text),
                    updated_at = EXCLUDED.updated_at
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
        return self.get_chat_session(session_id) or {"session_id": session_id, "title": title}

    @staticmethod
    def _decode_session_row(r: dict[str, Any]) -> dict[str, Any]:
        ep = r["enabled_plugins_json"]
        acl = r["acl_json"]
        return {
            "session_id": r["session_id"],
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

    def get_chat_session(self, session_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            r = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = %s",
                (session_id,),
            ).fetchone()
        return self._decode_session_row(r) if r else None

    def list_chat_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_sessions ORDER BY updated_at DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [self._decode_session_row(r) for r in rows]

    def delete_chat_session(self, session_id: str) -> bool:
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
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO chat_messages (session_id, role, content, blocks_json, meta_json, created_at)
                VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s)
                RETURNING id
                """,
                (
                    session_id,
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

    def get_ops_overview_stats(self) -> dict[str, Any]:
        with self._pool.connection() as conn:
            traces = conn.execute(
                "SELECT endpoint, cache_hit, verified, retry_count, latency_ms, total_tokens FROM request_traces"
            ).fetchall()
            approvals = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM approval_tickets GROUP BY status"
            ).fetchall()
            incidents = conn.execute(
                "SELECT COUNT(*) AS cnt, AVG(noise_reduction_pct) AS avg_nr, SUM(raw_event_count) AS raw_sum FROM incident_records"
            ).fetchone()
            ingests = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM ingest_jobs GROUP BY status"
            ).fetchall()
            sess_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM chat_sessions").fetchone()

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


def create_trace_store(settings: Settings | None = None) -> TraceAndMemoryStore | PostgresTraceStore:
    """根据配置自动返回 PostgreSQL 分布式存储或单机 SQLite 存储。"""
    cfg = settings or get_settings()
    if cfg.pg_dsn.strip():
        return PostgresTraceStore(cfg.pg_dsn.strip())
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
