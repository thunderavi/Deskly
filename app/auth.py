import os
import secrets
from typing import Any

import psycopg
from psycopg.rows import dict_row

# Demo employee allowlist (no password; NOT real authentication)
DEMO_EMPLOYEE_IDS = ("E101", "E102")
SESSION_COOKIE_NAME = "deskly_session"


def _get_conn():
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql://helpdesk:helpdesk_secret@localhost:5432/helpdesk_db",
    )
    return psycopg.connect(db_url, row_factory=dict_row, connect_timeout=5)


def _format_user(row: dict[str, Any]) -> dict[str, Any]:
    full = str(row["full_name"]).strip()
    parts = full.split()
    first = parts[0] if parts else full
    initials = "".join(p[0].upper() for p in parts[:2]) or row["employee_id"][:2]
    return {
        "employee_id": row["employee_id"],
        "full_name": full,
        "first_name": first,
        "initials": initials,
        "department": row["department"],
        "role": row["role"],
    }


def ensure_auth_and_seed_tables() -> None:
    """Create demo_sessions table, add employee_id to conversations, and seed missing E101/E102 tickets."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS demo_sessions (
                token VARCHAR(128) PRIMARY KEY,
                employee_id VARCHAR(16) NOT NULL REFERENCES employees(employee_id) ON DELETE CASCADE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '30 days')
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
            CREATE INDEX IF NOT EXISTS idx_conv_employee_id
                ON conversations(employee_id, updated_at DESC);
            """
        )
        # Idempotently seed distinct tickets for E101 and E102 without overwriting existing data
        cur.execute(
            """
            INSERT INTO tickets (ticket_id, employee_id, category, subject, description, priority, status) VALUES
            ('TKT-101', 'E101', 'IT', 'VPN disconnects intermittently on macOS',
             'GlobalProtect VPN drops every 20 minutes when working from home on MacBook Pro 16 M3.',
             'high', 'open'),
            ('TKT-102', 'E102', 'HR', 'Confirm carry-over leave eligibility',
             'Please confirm how many of my unused annual leave days will carry over to next year.',
             'medium', 'in_progress')
            ON CONFLICT (ticket_id) DO NOTHING;
            """
        )
        conn.commit()


def list_demo_users() -> list[dict[str, Any]]:
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT employee_id, full_name, department, role
            FROM employees
            WHERE employee_id = ANY(%s)
            ORDER BY employee_id ASC
            """,
            (list(DEMO_EMPLOYEE_IDS),),
        )
        rows = cur.fetchall()
    return [_format_user(r) for r in rows]


def create_demo_session(employee_id: str) -> tuple[str, dict[str, Any]] | None:
    emp_id = (employee_id or "").strip().upper()
    if emp_id not in DEMO_EMPLOYEE_IDS:
        return None
    token = secrets.token_urlsafe(32)
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT employee_id, full_name, department, role
            FROM employees
            WHERE employee_id = %s
            """,
            (emp_id,),
        )
        emp_row = cur.fetchone()
        if not emp_row:
            return None
        cur.execute(
            """
            INSERT INTO demo_sessions (token, employee_id, expires_at)
            VALUES (%s, %s, NOW() + INTERVAL '30 days')
            """,
            (token, emp_id),
        )
        conn.commit()
    return token, _format_user(emp_row)


def get_session_user(token: str | None) -> dict[str, Any] | None:
    if not token or not isinstance(token, str):
        return None
    clean_tok = token.strip()
    if len(clean_tok) < 16:
        return None
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.employee_id, e.full_name, e.department, e.role
            FROM demo_sessions s
            JOIN employees e ON s.employee_id = e.employee_id
            WHERE s.token = %s AND s.expires_at > NOW()
            """,
            (clean_tok,),
        )
        row = cur.fetchone()
    return _format_user(row) if row else None


def delete_session(token: str | None) -> None:
    if not token:
        return
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM demo_sessions WHERE token = %s", (token.strip(),))
        conn.commit()


def list_employee_directory_names() -> list[dict[str, str]]:
    """Return minimal (employee_id, full_name, first_name) list for cross-employee access blocking."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT employee_id, full_name FROM employees ORDER BY employee_id")
        rows = cur.fetchall()
    out = []
    for r in rows:
        full = str(r["full_name"]).strip()
        first = full.split()[0] if full else ""
        out.append({"employee_id": r["employee_id"], "full_name": full, "first_name": first})
    return out
