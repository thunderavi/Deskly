import os
import uuid
import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

mcp = FastMCP("hr-it-postgres-mcp")


def _get_conn():
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql://helpdesk:helpdesk_secret@localhost:5432/helpdesk_db",
    )
    return psycopg.connect(db_url, row_factory=dict_row, connect_timeout=5)


def _mask_email(email: str) -> str:
    if "@" not in email:
        return "[REDACTED_EMAIL]"
    local, domain = email.split("@", 1)
    prefix = local[:2] if len(local) > 2 else local[:1]
    return f"{prefix}***@{domain}"


def _mask_phone(phone: str) -> str:
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) < 4:
        return "[REDACTED_PHONE]"
    return f"***-***-{digits[-4:]}"


@mcp.tool()
def get_employee_leave_balance(employee_id: str) -> dict:
    """Get remaining annual and sick leave days for an employee ID (e.g., E102)."""
    emp_id = employee_id.strip().upper()
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.employee_id, e.full_name, e.department,
                   lb.annual_leave_total, lb.annual_leave_used,
                   (lb.annual_leave_total - lb.annual_leave_used) AS annual_leave_remaining,
                   lb.sick_leave_total, lb.sick_leave_used,
                   (lb.sick_leave_total - lb.sick_leave_used) AS sick_leave_remaining
            FROM employees e
            JOIN leave_balances lb ON e.employee_id = lb.employee_id
            WHERE e.employee_id = %s
            """,
            (emp_id,),
        )
        row = cur.fetchone()
    if not row:
        return {"error": f"Employee {emp_id} not found."}
    return dict(row)


@mcp.tool()
def get_employee_profile(employee_id: str) -> dict:
    """Get masked HR profile (name, department, role, hire_date) for an employee ID."""
    emp_id = employee_id.strip().upper()
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT employee_id, full_name, department, role, email, phone, hire_date
            FROM employees
            WHERE employee_id = %s
            """,
            (emp_id,),
        )
        row = cur.fetchone()
    if not row:
        return {"error": f"Employee {emp_id} not found."}
    result = dict(row)
    result["email"] = _mask_email(result["email"])
    result["phone"] = _mask_phone(result["phone"])
    result["hire_date"] = str(result["hire_date"])
    return result


@mcp.tool()
def get_employee_it_assets(employee_id: str) -> dict:
    """Get assigned IT hardware assets (laptop, workstation, serial number) for an employee ID."""
    emp_id = employee_id.strip().upper()
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT asset_id, employee_id, device_type, model, serial_number, assigned_date, status
            FROM it_assets
            WHERE employee_id = %s
            """,
            (emp_id,),
        )
        rows = cur.fetchall()
    if not rows:
        return {"employee_id": emp_id, "assets": [], "message": "No IT assets found."}
    assets = []
    for r in rows:
        d = dict(r)
        d["assigned_date"] = str(d["assigned_date"])
        assets.append(d)
    return {"employee_id": emp_id, "assets": assets}


@mcp.tool()
def list_employees() -> dict:
    """List all employees with leave balances and assigned IT asset summaries (PII masked)."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.employee_id, e.full_name, e.department, e.role, e.hire_date,
                   lb.annual_leave_total, lb.annual_leave_used,
                   (lb.annual_leave_total - lb.annual_leave_used) AS annual_leave_remaining,
                   lb.sick_leave_total, lb.sick_leave_used,
                   (lb.sick_leave_total - lb.sick_leave_used) AS sick_leave_remaining,
                   ia.asset_id, ia.device_type, ia.model AS device_model, ia.status AS asset_status
            FROM employees e
            LEFT JOIN leave_balances lb ON e.employee_id = lb.employee_id
            LEFT JOIN it_assets ia ON e.employee_id = ia.employee_id
            ORDER BY e.employee_id
            """
        )
        rows = cur.fetchall()
    employees = []
    for r in rows:
        d = dict(r)
        d["hire_date"] = str(d["hire_date"])
        employees.append(d)
    return {"employees": employees, "count": len(employees)}


@mcp.tool()
def list_tickets(employee_id: str = "") -> dict:
    """List HR/IT support tickets, optionally filtered by employee_id."""
    emp_id = employee_id.strip().upper()
    with _get_conn() as conn, conn.cursor() as cur:
        if emp_id:
            cur.execute(
                """
                SELECT ticket_id, employee_id, category, subject, description, priority, status, created_at
                FROM tickets
                WHERE employee_id = %s
                ORDER BY created_at DESC
                LIMIT 50
                """,
                (emp_id,),
            )
        else:
            cur.execute(
                """
                SELECT ticket_id, employee_id, category, subject, description, priority, status, created_at
                FROM tickets
                ORDER BY created_at DESC
                LIMIT 50
                """
            )
        rows = cur.fetchall()
    tickets = []
    for r in rows:
        d = dict(r)
        d["created_at"] = str(d["created_at"])
        tickets.append(d)
    return {"tickets": tickets, "count": len(tickets)}


@mcp.tool()
def create_ticket(
    employee_id: str,
    category: str,
    subject: str,
    description: str,
    priority: str = "medium",
) -> dict:
    """Create an HR or IT support ticket in PostgreSQL and return the ticket record."""
    ticket_id = f"TKT-{uuid.uuid4().hex[:6].upper()}"
    emp_id = employee_id.strip().upper() if employee_id else "UNKNOWN"
    cat = category.strip().upper()
    if cat not in ("HR", "IT"):
        cat = "IT"
    prio = priority.strip().lower()
    if prio not in ("low", "medium", "high"):
        prio = "medium"

    clean_subject = subject[:200].strip()
    norm_subject = clean_subject.lower().rstrip(".!? ")

    with _get_conn() as conn, conn.cursor() as cur:
        # Idempotency guard: avoid creating duplicate open tickets within 15 seconds
        cur.execute(
            """
            SELECT ticket_id, employee_id, category, subject, description, priority, status, created_at
            FROM tickets
            WHERE employee_id = %s
              AND category = %s
              AND status = 'open'
              AND RTRIM(LOWER(subject), '.!? ') = %s
              AND created_at >= NOW() - INTERVAL '15 seconds'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (emp_id, cat, norm_subject),
        )
        existing = cur.fetchone()
        if existing:
            result = dict(existing)
            result["created_at"] = str(result["created_at"])
            result["duplicate_prevented"] = True
            return result

        cur.execute(
            """
            INSERT INTO tickets (ticket_id, employee_id, category, subject, description, priority, status)
            VALUES (%s, %s, %s, %s, %s, %s, 'open')
            RETURNING ticket_id, employee_id, category, subject, description, priority, status, created_at
            """,
            (ticket_id, emp_id, cat, clean_subject, description, prio),
        )
        row = cur.fetchone()
        conn.commit()
    result = dict(row)
    result["created_at"] = str(result["created_at"])
    return result


@mcp.tool()
def update_ticket_status(ticket_id: str, status: str) -> dict:
    """Update a ticket's status (open, in_progress, resolved) and return the updated ticket."""
    tid = ticket_id.strip().upper()
    norm = status.strip().lower().replace(" ", "_")
    if norm not in ("open", "in_progress", "resolved"):
        return {"error": f"Invalid status '{status}'. Use open, in_progress, or resolved."}
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE tickets
            SET status = %s
            WHERE ticket_id = %s
            RETURNING ticket_id, employee_id, category, subject, description, priority, status, created_at
            """,
            (norm, tid),
        )
        row = cur.fetchone()
        conn.commit()
    if not row:
        return {"error": f"Ticket {tid} not found."}
    result = dict(row)
    result["created_at"] = str(result["created_at"])
    return result


if __name__ == "__main__":
    mcp.run(transport="stdio")
