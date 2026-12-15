"""PostgreSQL 16 多轮会话、消息、事件账本、分叉与持久化用户插件配置子仓储。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any


class PgChatRepoMixin:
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
        role: str = "viewer",
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        eff_project = (project_id or "").strip()
        from psycopg import errors as pg_errors

        try:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role) as conn:
                cur = conn.execute(
                    """
                    INSERT INTO chat_sessions (
                        session_id, tenant_id, owner_user_id, title, enabled_plugins_json,
                        model_provider, model_name, acl_json, summary_text, project_id, message_count, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s, %s, 0, %s, %s)
                    ON CONFLICT(session_id) DO UPDATE SET
                        title = CASE WHEN chat_sessions.title = '新对话' AND EXCLUDED.title != '新对话'
                                     THEN EXCLUDED.title ELSE chat_sessions.title END,
                        enabled_plugins_json = EXCLUDED.enabled_plugins_json,
                        model_provider = EXCLUDED.model_provider,
                        model_name = EXCLUDED.model_name,
                        acl_json = EXCLUDED.acl_json,
                        summary_text = COALESCE(%s, chat_sessions.summary_text),
                        project_id = CASE WHEN EXCLUDED.project_id != '' THEN EXCLUDED.project_id ELSE chat_sessions.project_id END,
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
                        eff_project,
                        now,
                        now,
                        summary_text,
                        role,
                    ),
                )
                if not cur.rowcount:
                    raise PermissionError(
                        f"Chat session '{session_id}' belongs to another user or tenant."
                    )
        except (pg_errors.InsufficientPrivilege, pg_errors.UniqueViolation) as exc:
            raise PermissionError(
                f"Chat session '{session_id}' conflict or access denied."
            ) from exc
        return self.get_chat_session(
            session_id, tenant_id=tenant_id, owner_user_id=owner_user_id, role=role
        ) or {
            "session_id": session_id,
            "tenant_id": tenant_id,
            "owner_user_id": owner_user_id,
            "title": title,
        }

    @staticmethod
    def _decode_session_row(r: dict[str, Any]) -> dict[str, Any]:
        ep = r["enabled_plugins_json"]
        acl = r["acl_json"]
        return {
            "session_id": r["session_id"],
            "tenant_id": r.get("tenant_id", "default"),
            "owner_user_id": r.get("owner_user_id", "u_oncall"),
            "project_id": str(r.get("project_id") or ""),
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
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clean_pid = (project_id or "").strip()
        if tenant_id is not None and owner_user_id is not None:
            with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "viewer") as conn:
                clauses = ["s.tenant_id = %s"]
                params: list[Any] = [tenant_id]
                if role != "platform_admin":
                    clauses.append("s.owner_user_id = %s")
                    params.append(owner_user_id)
                if clean_pid:
                    clauses.append("s.project_id = %s")
                    params.append(clean_pid)
                params.append(limit)
                rows = conn.execute(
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
                    WHERE {' AND '.join(clauses)}
                    ORDER BY COALESCE(s.pinned, FALSE) DESC, s.updated_at DESC
                    LIMIT %s
                    """,
                    tuple(params),
                ).fetchall()
            return [self._decode_session_row(r) for r in rows]
        with self._system_lookup_connection() as conn:
            where_sql = "WHERE s.project_id = %s" if clean_pid else ""
            params_sys: tuple[Any, ...] = (clean_pid, limit) if clean_pid else (limit,)
            rows = conn.execute(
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
                {where_sql}
                ORDER BY COALESCE(s.pinned, FALSE) DESC, s.updated_at DESC
                LIMIT %s
                """,
                params_sys,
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
            cur = conn.execute(
                "DELETE FROM chat_sessions WHERE session_id = %s AND tenant_id = %s",
                (session_id, eff_tid),
            )
            conn.execute(
                "DELETE FROM chat_messages WHERE session_id = %s AND tenant_id = %s",
                (session_id, eff_tid),
            )
            conn.execute(
                "DELETE FROM conversation_turns WHERE session_id = %s AND tenant_id = %s",
                (session_id, eff_tid),
            )
            conn.execute(
                "DELETE FROM session_events WHERE session_id = %s AND tenant_id = %s",
                (session_id, eff_tid),
            )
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
            # 克隆压缩后的 system_context 锚点行，防止分叉会话丢失历史上下文锚点
            anchor_rows = conn.execute(
                """
                SELECT role, content, created_at
                FROM conversation_turns
                WHERE session_id = %s AND role = 'system_context'
                ORDER BY id ASC
                """,
                (source_session_id,),
            ).fetchall()
            for a_row in anchor_rows:
                conn.execute(
                    """
                    INSERT INTO conversation_turns (session_id, tenant_id, owner_user_id, role, content, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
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
        from boardops.harness.plugin_settings import (
            normalize_disabled_tools,
            normalize_plugin_configs,
        )

        now = datetime.now(UTC).isoformat()
        with self.tenant_scoped_connection(tenant_id, owner_user_id, role or "engineer") as conn:
            # 事务级咨询锁消除首次写入（expected_revision=0、行尚未存在）时 SELECT FOR UPDATE 无法加锁的并发覆写竞态
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"plugin_settings:{tenant_id}:{owner_user_id}",),
            )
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
