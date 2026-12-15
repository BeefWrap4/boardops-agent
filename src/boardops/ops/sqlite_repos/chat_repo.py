"""SQLite 单机版多轮会话、消息、事件账本、分叉与持久化用户插件配置子仓储。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any


class SqliteChatRepoMixin:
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
        project_id: str | None = None,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
        role: str | None = None,
    ) -> dict[str, Any]:
        _ = role
        now = datetime.now(UTC).isoformat()
        eff_project = (project_id or "").strip()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, tenant_id, owner_user_id, title, enabled_plugins_json,
                    model_provider, model_name, acl_json, summary_text, project_id, message_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    title = CASE WHEN chat_sessions.title = '新对话' AND excluded.title != '新对话'
                                 THEN excluded.title ELSE chat_sessions.title END,
                    enabled_plugins_json = excluded.enabled_plugins_json,
                    model_provider = excluded.model_provider,
                    model_name = excluded.model_name,
                    acl_json = excluded.acl_json,
                    summary_text = COALESCE(?, chat_sessions.summary_text),
                    project_id = CASE WHEN excluded.project_id != '' THEN excluded.project_id ELSE chat_sessions.project_id END,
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
                    eff_project,
                    now,
                    now,
                    summary_text,
                    role or "viewer",
                ),
            )
            if cur.rowcount == 0:
                raise PermissionError(
                    f"Chat session '{session_id}' belongs to another user or tenant."
                )
        return self.get_chat_session(
            session_id, tenant_id=tenant_id, owner_user_id=owner_user_id, role=role
        ) or {
            "session_id": session_id,
            "tenant_id": tenant_id,
            "owner_user_id": owner_user_id,
            "title": title,
        }

    @staticmethod
    def _row_to_session(r: sqlite3.Row) -> dict[str, Any]:
        col_names = set(r.keys())
        return {
            "session_id": r["session_id"],
            "tenant_id": r["tenant_id"],
            "owner_user_id": r["owner_user_id"],
            "project_id": str(r["project_id"] or "") if "project_id" in col_names else "",
            "title": r["title"],
            "enabled_plugins": json.loads(r["enabled_plugins_json"]),
            "model_provider": r["model_provider"],
            "model_name": r["model_name"],
            "acl": json.loads(r["acl_json"]),
            "summary_text": r["summary_text"],
            "message_count": int(r["message_count"]),
            "tainted": bool(r["tainted"]) if "tainted" in col_names else False,
            "pinned": bool(r["pinned"]) if "pinned" in col_names else False,
            "pending_approval_count": int(r["pending_approval_count"])
            if "pending_approval_count" in col_names
            else 0,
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
        if (
            owner_user_id is not None
            and role != "platform_admin"
            and r["owner_user_id"] != owner_user_id
        ):
            return None
        return self._row_to_session(r)

    def list_chat_sessions(
        self,
        limit: int = 50,
        *,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            clauses.append("s.tenant_id = ?")
            params.append(tenant_id)
        if owner_user_id is not None and role != "platform_admin":
            clauses.append("s.owner_user_id = ?")
            params.append(owner_user_id)
        if project_id is not None and project_id.strip():
            clauses.append("s.project_id = ?")
            params.append(project_id.strip())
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
                {where}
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
            cur = self._conn.execute(
                "DELETE FROM chat_sessions WHERE session_id = ?", (session_id,)
            )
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
            # 克隆压缩后的 system_context 锚点行，防止分叉会话丢失历史上下文锚点
            anchor_rows = self._conn.execute(
                """
                SELECT role, content, created_at
                FROM conversation_turns
                WHERE session_id = ? AND tenant_id = ? AND role = 'system_context'
                ORDER BY id ASC
                """,
                (source_session_id, tenant_id),
            ).fetchall()
            for a_row in anchor_rows:
                self._conn.execute(
                    """
                    INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_sid,
                        tenant_id,
                        eff_owner,
                        a_row["role"],
                        str(a_row["content"])[:2000],
                        a_row["created_at"] or now,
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
                        (
                            new_sid,
                            tenant_id,
                            eff_owner,
                            m["role"],
                            str(m["content"])[:2000],
                            m.get("created_at") or now,
                        ),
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
        forked = self.get_chat_session(
            new_sid, tenant_id=tenant_id, owner_user_id=eff_owner, role=role
        ) or {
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
        raw_enabled = (
            json.loads(row["default_enabled_plugins_json"])
            if row["default_enabled_plugins_json"] is not None
            else None
        )
        raw_disabled = json.loads(row["disabled_tools_json"] or "[]")
        raw_cfgs = json.loads(row["plugin_configs_json"] or "{}")
        return {
            "default_enabled_plugins": [str(x) for x in raw_enabled]
            if isinstance(raw_enabled, list)
            else None,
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
            cur_cfgs = normalize_plugin_configs(
                json.loads(row["plugin_configs_json"] or "{}") if row else None
            )

            next_enabled = (
                (
                    [str(x) for x in default_enabled_plugins]
                    if isinstance(default_enabled_plugins, list)
                    else None
                )
                if update_default_enabled
                else cur_enabled
            )
            next_disabled = (
                normalize_disabled_tools(disabled_tools)
                if disabled_tools is not None
                else normalize_disabled_tools(cur_disabled)
            )
            next_cfgs = (
                normalize_plugin_configs(plugin_configs, base=cur_cfgs)
                if plugin_configs is not None
                else cur_cfgs
            )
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
                    json.dumps(next_enabled, ensure_ascii=False)
                    if next_enabled is not None
                    else None,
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
