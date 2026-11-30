"""Employee/card registry and attendance operations backed by PostgreSQL.

Add employees to ``EMPLOYEES`` and they are upserted into PostgreSQL at backend startup.
Each dictionary key is the NFC card UID; ``employee_id`` is the employee code.
"""
from typing import Dict, Optional

from app.database import get_connection
from app.database import find_employee as find_employee_in_db
from app.database import record_tap as record_tap_in_db

EMPLOYEES: Dict[str, Dict[str, str]] = {
    "0011558829": {
        "employee_id": "0011558829",
        "employee_name": "Aditya",
        "department": "R&I",
    },
    "0005328154": {
        "employee_id": "0005328154",
        "employee_name": "Shubham",
        "department": "R&I",
    },
    "0011482126": {
        "employee_id": "0011482126",
        "employee_name": "Gaurav",
        "department": "R&I",
    },
}


def sync_employees_to_db() -> None:
    """Upsert configured employees and their NFC card links without touching attendance or photos."""
    with get_connection() as connection, connection.cursor() as cursor:
        for card_uid, employee in EMPLOYEES.items():
            cursor.execute(
                """
                INSERT INTO employees (emp_code, full_name, department)
                VALUES (%s, %s, %s)
                ON CONFLICT (emp_code) DO UPDATE
                SET full_name = EXCLUDED.full_name,
                    department = EXCLUDED.department,
                    is_active = TRUE
                RETURNING id
                """,
                (
                    employee["employee_id"].strip(),
                    employee["employee_name"].strip(),
                    employee.get("department"),
                ),
            )
            employee_pk = cursor.fetchone()[0]
            cursor.execute(
                """
                INSERT INTO nfc_cards (card_uid, employee_id)
                VALUES (%s, %s)
                ON CONFLICT (card_uid) DO UPDATE
                SET employee_id = EXCLUDED.employee_id, is_active = TRUE
                """,
                (card_uid.strip().upper(), employee_pk),
            )


def find_employee(nfc_uid: str) -> Optional[Dict]:
    """Return the active employee registered to this NFC card, if any."""
    return find_employee_in_db(nfc_uid)


def record_tap(nfc_uid: str) -> Optional[Dict]:
    """Persist this card tap and return its attendance result, if the card is registered."""
    return record_tap_in_db(nfc_uid)