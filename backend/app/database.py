
"""PostgreSQL access for employees, cards, attendance, and photos."""
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional
from zoneinfo import ZoneInfo
from contextlib import closing
import psycopg2
from psycopg2.extras import RealDictCursor

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:postgres@10.1.2.3:5432/nfc_attendance",
)
IST = ZoneInfo("Asia/Kolkata")


def get_connection():
    connection = psycopg2.connect(DATABASE_URL)
    with connection.cursor() as cursor:
        cursor.execute("SET TIME ZONE 'Asia/Kolkata'")
    return connection


def init_db() -> None:
    schema_path = Path(__file__).resolve().parents[1] / "schema.sql"
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(schema_path.read_text(encoding="utf-8"))


def find_employee(card_uid: str) -> Optional[Dict]:
    with get_connection() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            """
            SELECT e.id, e.emp_code AS employee_id, e.full_name AS employee_name,
                   e.department, c.card_uid
            FROM nfc_cards c
            JOIN employees e ON e.id = c.employee_id
            WHERE c.card_uid = %s AND c.is_active AND e.is_active
            """,
            (card_uid.strip().upper(),),
        )
        return cursor.fetchone()


def register_card(card_uid: str, employee_id: int) -> None:
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO nfc_cards (card_uid, employee_id)
            VALUES (%s, %s)
            ON CONFLICT (card_uid) DO UPDATE
            SET employee_id = EXCLUDED.employee_id, is_active = TRUE
            """,
            (card_uid.strip().upper(), employee_id),
        )


def record_tap(card_uid: str) -> Optional[Dict]:
    """Resolve a card and record the next IN/OUT event atomically."""
    with get_connection() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            """
            SELECT e.id, e.emp_code AS employee_id, e.full_name AS employee_name,
                   e.department, c.card_uid
            FROM nfc_cards c
            JOIN employees e ON e.id = c.employee_id
            WHERE c.card_uid = %s AND c.is_active AND e.is_active
            FOR UPDATE OF e
            """,
            (card_uid.strip().upper(),),
        )
        employee = cursor.fetchone()
        if employee is None:
            return None

        cursor.execute(
            """
            SELECT direction, tapped_at
            FROM attendance_logs
            WHERE employee_id = %s
            ORDER BY tapped_at DESC
            LIMIT 1
            """,
            (employee["id"],),
        )
        previous = cursor.fetchone()
        if previous and (datetime.now(IST) - previous["tapped_at"]).total_seconds() < 30:
            employee.update(direction=previous["direction"], tapped_at=previous["tapped_at"], duplicate=True)
            return employee

        direction = "OUT" if previous and previous["direction"] == "IN" else "IN"
        cursor.execute(
            """
            INSERT INTO attendance_logs (employee_id, direction)
            VALUES (%s, %s)
            RETURNING tapped_at
            """,
            (employee["id"], direction),
        )
        employee.update(direction=direction, tapped_at=cursor.fetchone()["tapped_at"], duplicate=False)
        return employee


def get_photo(employee_id: int):
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT photo, mime_type FROM employee_photos WHERE employee_id = %s",
            (employee_id,),
        )
        return cursor.fetchone()


def save_photo(employee_id: int, photo: bytes, mime_type: str = "image/jpeg") -> None:
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO employee_photos (employee_id, photo, mime_type)
            VALUES (%s, %s, %s)
            ON CONFLICT (employee_id) DO UPDATE
            SET photo = EXCLUDED.photo, mime_type = EXCLUDED.mime_type,
                updated_at = now()
            """,
            (employee_id, psycopg2.Binary(photo), mime_type),
        )

# ---------------------------------------------------------------------------
# Light relay acknowledgements (topic relayACK) and latest device state.
# These helpers close their connection explicitly because they run in polling loops.
# ---------------------------------------------------------------------------

def _device_key(device_id: str) -> str:
    return (device_id or "").strip().lower()


def record_ack(device_id: str, state: int) -> int:
    """Store one acknowledgement in the history AND update the latest device state, atomically.
    Returns the new ack_data.id. An older ack can never overwrite a newer latest-state row."""
    key = _device_key(device_id)
    with closing(get_connection()) as connection:
        with connection, connection.cursor() as cursor:
            cursor.execute(
                'INSERT INTO public.ack_data ("NM", state) VALUES (%s, %s) RETURNING id, "timestamp"',
                (key, state),
            )
            ack_id, acked_at = cursor.fetchone()
            cursor.execute(
                """
                INSERT INTO public.device_state (device_id, state, acked_at, ack_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (device_id) DO UPDATE
                SET state = EXCLUDED.state, acked_at = EXCLUDED.acked_at,
                    ack_id = EXCLUDED.ack_id, updated_at = now()
                WHERE device_state.ack_id IS NULL OR device_state.ack_id < EXCLUDED.ack_id
                """,
                (key, state, acked_at, ack_id),
            )
    return ack_id


def get_device_state(device_id: str) -> Optional[Dict]:
    """Latest known relay state: {state: 0|1, acked_at, ack_id, age_seconds} or None if never acknowledged.
    age_seconds is computed by PostgreSQL (now() - acked_at), so a clock difference between the
    backend PC and the database PC cannot make an old state look fresh."""
    key = _device_key(device_id)
    with closing(get_connection()) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            """
            SELECT state, acked_at, ack_id,
                   EXTRACT(EPOCH FROM (now() - acked_at))::float8 AS age_seconds
            FROM public.device_state
            WHERE device_id = %s
            """,
            (key,),
        )
        row = cursor.fetchone()
        if row is None:     # table not populated yet: fall back to the newest history row
            cursor.execute(
                """
                SELECT state, "timestamp" AS acked_at, id AS ack_id,
                       EXTRACT(EPOCH FROM (now() - "timestamp"))::float8 AS age_seconds
                FROM public.ack_data
                WHERE "NM" = %s AND state IN (0, 1) AND "timestamp" IS NOT NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (key,),
            )
            row = cursor.fetchone()
        return dict(row) if row else None


def get_latest_ack_id(device_id: str) -> int:
    """Highest ack_data.id for this device (0 if none). Taken BEFORE publishing a command: only
    acknowledgements with a larger id can confirm that command."""
    key = _device_key(device_id)
    with closing(get_connection()) as connection, connection.cursor() as cursor:
        cursor.execute('SELECT COALESCE(MAX(id), 0) FROM public.ack_data WHERE "NM" = %s', (key,))
        return int(cursor.fetchone()[0])


def find_ack_after(device_id: str, after_id: int) -> list:
    """Acknowledgements for this device newer than `after_id`, oldest first: [{id, state}, ...]."""
    key = _device_key(device_id)
    with closing(get_connection()) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            """
            SELECT id, state
            FROM public.ack_data
            WHERE "NM" = %s AND id > %s AND state IN (0, 1)
            ORDER BY id ASC
            """,
            (key, after_id),
        )
        return [dict(r) for r in cursor.fetchall()]