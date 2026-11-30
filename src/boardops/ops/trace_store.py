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
