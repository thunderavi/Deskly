import json
import os
from typing import Any

import psycopg
from psycopg.rows import dict_row


def _get_conn():
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql://helpdesk:helpdesk_secret@localhost:5432/helpdesk_db",
    )
    return psycopg.connect(db_url, row_factory=dict_row, connect_timeout=5)


def ensure_conversation_tables() -> None:
    """Create conversation persistence tables (with per-employee scoping) if missing."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id VARCHAR(64) PRIMARY KEY,
                employee_id VARCHAR(16) NOT NULL DEFAULT '',
                title VARCHAR(120) NOT NULL DEFAULT 'New conversation',
                is_voice BOOLEAN NOT NULL DEFAULT FALSE,
                active_topic VARCHAR(160) NOT NULL DEFAULT '',
                active_section VARCHAR(160) NOT NULL DEFAULT '',
                offered_options JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        cur.execute(
            """
            ALTER TABLE conversations
            ADD COLUMN IF NOT EXISTS employee_id VARCHAR(16) NOT NULL DEFAULT '';
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_messages (
                id BIGSERIAL PRIMARY KEY,
                conversation_id VARCHAR(64) NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
                role VARCHAR(16) NOT NULL,
                text TEXT NOT NULL,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_conv_messages_conv_id
                ON conversation_messages(conversation_id, id);
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_conv_employee_id
                ON conversations(employee_id, updated_at DESC);
            """
        )
        conn.commit()


def _format_conv_row(row: dict[str, Any], messages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    opts = row.get("offered_options")
    if isinstance(opts, str):
        try:
            opts = json.loads(opts)
        except Exception:
            opts = []
    out: dict[str, Any] = {
        "id": row["conversation_id"],
        "employee_id": row.get("employee_id") or "",
        "title": row["title"],
        "isVoice": bool(row["is_voice"]),
        "active_topic": row.get("active_topic") or "",
        "active_section": row.get("active_section") or "",
        "offered_options": opts if isinstance(opts, list) else [],
        "updatedAt": row["updated_at"].isoformat() if row.get("updated_at") else "",
        "createdAt": row["created_at"].isoformat() if row.get("created_at") else "",
        "messageCount": int(row.get("message_count", 0)) if "message_count" in row else len(messages or []),
    }
    if messages is not None:
        out["messages"] = messages
    return out


def _format_msg_row(row: dict[str, Any]) -> dict[str, Any]:
    meta = row.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    msg: dict[str, Any] = {
        "id": row["id"],
        "role": row["role"],
        "text": row["text"],
        "createdAt": row["created_at"].isoformat() if row.get("created_at") else "",
    }
    if isinstance(meta, dict):
        for k, v in meta.items():
            if k not in ("role", "text", "audio_base64"):
                msg[k] = v
    return msg


def list_conversations(employee_id: str = "", limit: int = 100) -> list[dict[str, Any]]:
    emp_id = (employee_id or "").strip().upper()
    with _get_conn() as conn, conn.cursor() as cur:
        if emp_id:
            cur.execute(
                """
                SELECT c.conversation_id, c.employee_id, c.title, c.is_voice,
                       c.active_topic, c.active_section, c.offered_options,
                       c.created_at, c.updated_at,
                       COUNT(m.id) AS message_count
                FROM conversations c
                LEFT JOIN conversation_messages m ON c.conversation_id = m.conversation_id
                WHERE c.employee_id = %s
                GROUP BY c.conversation_id
                ORDER BY c.updated_at DESC
                LIMIT %s
                """,
                (emp_id, max(1, min(limit, 500))),
            )
        else:
            cur.execute(
                """
                SELECT c.conversation_id, c.employee_id, c.title, c.is_voice,
                       c.active_topic, c.active_section, c.offered_options,
                       c.created_at, c.updated_at,
                       COUNT(m.id) AS message_count
                FROM conversations c
                LEFT JOIN conversation_messages m ON c.conversation_id = m.conversation_id
                GROUP BY c.conversation_id
                ORDER BY c.updated_at DESC
                LIMIT %s
                """,
                (max(1, min(limit, 500)),),
            )
        rows = cur.fetchall()
    return [_format_conv_row(r) for r in rows]


def get_conversation(conversation_id: str, employee_id: str = "") -> dict[str, Any] | None:
    cid = conversation_id.strip()
    emp_id = (employee_id or "").strip().upper()
    if not cid:
        return None
    with _get_conn() as conn, conn.cursor() as cur:
        if emp_id:
            cur.execute(
                """
                SELECT conversation_id, employee_id, title, is_voice,
                       active_topic, active_section, offered_options,
                       created_at, updated_at
                FROM conversations
                WHERE conversation_id = %s AND employee_id = %s
                """,
                (cid, emp_id),
            )
        else:
            cur.execute(
                """
                SELECT conversation_id, employee_id, title, is_voice,
                       active_topic, active_section, offered_options,
                       created_at, updated_at
                FROM conversations
                WHERE conversation_id = %s
                """,
                (cid,),
            )
        row = cur.fetchone()
        if not row:
            return None
        cur.execute(
            """
            SELECT id, role, text, metadata, created_at
            FROM conversation_messages
            WHERE conversation_id = %s
            ORDER BY id ASC
            """,
            (cid,),
        )
        msg_rows = cur.fetchall()
    return _format_conv_row(row, [_format_msg_row(m) for m in msg_rows])


def upsert_conversation(
    conversation_id: str,
    employee_id: str,
    title: str = "New conversation",
    is_voice: bool = False,
    active_topic: str = "",
    active_section: str = "",
    offered_options: list[str] | None = None,
) -> dict[str, Any]:
    cid = conversation_id.strip()[:64]
    emp_id = employee_id.strip().upper()[:16]
    clean_title = (title or "New conversation").strip()[:120]
    opts_json = json.dumps(list(offered_options or [])[:8])
    with _get_conn() as conn, conn.cursor() as cur:
        # Never allow one employee to overwrite another employee's conversation
        cur.execute("SELECT employee_id FROM conversations WHERE conversation_id = %s", (cid,))
        existing = cur.fetchone()
        if existing and existing["employee_id"] and existing["employee_id"] != emp_id:
            raise PermissionError("Conversation belongs to another employee.")
        cur.execute(
            """
            INSERT INTO conversations (
                conversation_id, employee_id, title, is_voice, active_topic, active_section, offered_options
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (conversation_id) DO UPDATE SET
                title = EXCLUDED.title,
                is_voice = (conversations.is_voice OR EXCLUDED.is_voice),
                active_topic = EXCLUDED.active_topic,
                active_section = EXCLUDED.active_section,
                offered_options = EXCLUDED.offered_options,
                updated_at = NOW()
            RETURNING conversation_id, employee_id, title, is_voice,
                      active_topic, active_section, offered_options,
                      created_at, updated_at
            """,
            (cid, emp_id, clean_title, bool(is_voice), active_topic[:160], active_section[:160], opts_json),
        )
        row = cur.fetchone()
        conn.commit()
    return _format_conv_row(row)


def patch_conversation(
    conversation_id: str,
    employee_id: str,
    title: str | None = None,
    is_voice: bool | None = None,
    active_topic: str | None = None,
    active_section: str | None = None,
    offered_options: list[str] | None = None,
) -> dict[str, Any] | None:
    cid = conversation_id.strip()
    emp_id = employee_id.strip().upper()
    updates: list[str] = []
    params: list[Any] = []
    if title is not None:
        updates.append("title = %s")
        params.append(title.strip()[:120] or "New conversation")
    if is_voice is not None:
        updates.append("is_voice = %s")
        params.append(bool(is_voice))
    if active_topic is not None:
        updates.append("active_topic = %s")
        params.append(active_topic[:160])
    if active_section is not None:
        updates.append("active_section = %s")
        params.append(active_section[:160])
    if offered_options is not None:
        updates.append("offered_options = %s::jsonb")
        params.append(json.dumps(list(offered_options)[:8]))
    if not updates:
        return get_conversation(cid, employee_id=emp_id)
    updates.append("updated_at = NOW()")
    params.extend([cid, emp_id])
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE conversations
            SET {', '.join(updates)}
            WHERE conversation_id = %s AND employee_id = %s
            RETURNING conversation_id, employee_id, title, is_voice,
                      active_topic, active_section, offered_options,
                      created_at, updated_at
            """,
            tuple(params),
        )
        row = cur.fetchone()
        conn.commit()
    return _format_conv_row(row) if row else None


def delete_conversation(conversation_id: str, employee_id: str) -> bool:
    cid = conversation_id.strip()
    emp_id = employee_id.strip().upper()
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM conversations WHERE conversation_id = %s AND employee_id = %s RETURNING conversation_id",
            (cid, emp_id),
        )
        deleted = cur.fetchone() is not None
        conn.commit()
    return deleted


def append_message(
    conversation_id: str,
    employee_id: str,
    role: str,
    text: str,
    metadata: dict[str, Any] | None = None,
    title: str | None = None,
    is_voice: bool | None = None,
    active_topic: str | None = None,
    active_section: str | None = None,
    offered_options: list[str] | None = None,
) -> dict[str, Any]:
    cid = conversation_id.strip()[:64]
    emp_id = employee_id.strip().upper()[:16]
    clean_role = "user" if role == "user" else "ai"
    clean_meta = {
        k: v
        for k, v in (metadata or {}).items()
        if k not in ("role", "text", "audio_base64")
    }
    meta_json = json.dumps(clean_meta)

    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT employee_id FROM conversations WHERE conversation_id = %s", (cid,))
        existing = cur.fetchone()
        if existing and existing["employee_id"] and existing["employee_id"] != emp_id:
            raise PermissionError("Conversation belongs to another employee.")
        cur.execute(
            """
            INSERT INTO conversations (conversation_id, employee_id, title, is_voice)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (conversation_id) DO NOTHING
            """,
            (cid, emp_id, (title or text or "New conversation").strip()[:56], bool(is_voice)),
        )
        cur.execute(
            """
            INSERT INTO conversation_messages (conversation_id, role, text, metadata)
            VALUES (%s, %s, %s, %s::jsonb)
            RETURNING id, role, text, metadata, created_at
            """,
            (cid, clean_role, text, meta_json),
        )
        msg_row = cur.fetchone()

        updates = ["updated_at = NOW()"]
        params: list[Any] = []
        if title is not None:
            updates.append("title = %s")
            params.append(title.strip()[:120] or "New conversation")
        if is_voice is not None:
            updates.append("is_voice = (is_voice OR %s)")
            params.append(bool(is_voice))
        if active_topic is not None:
            updates.append("active_topic = %s")
            params.append(active_topic[:160])
        if active_section is not None:
            updates.append("active_section = %s")
            params.append(active_section[:160])
        if offered_options is not None:
            updates.append("offered_options = %s::jsonb")
            params.append(json.dumps(list(offered_options)[:8]))
        params.extend([cid, emp_id])
        cur.execute(
            f"UPDATE conversations SET {', '.join(updates)} WHERE conversation_id = %s AND employee_id = %s",
            tuple(params),
        )
        conn.commit()
    return _format_msg_row(msg_row)
