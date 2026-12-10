"""Expire overdue reservations and send collection reminders.

Usage:
    python scripts/expire_reservations.py

Run this once a day. For example:

    cron (Linux/macOS):
        0 2 * * * cd /path/to/COMP3019J-WebDevelop-Group21 && python scripts/expire_reservations.py

    Windows Task Scheduler:
        Program:   python.exe
        Arguments: scripts\\expire_reservations.py
        Start in:  C:\\path\\to\\COMP3019J-WebDevelop-Group21
        Trigger:   Daily
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common.db import connect  # noqa: E402
from reservation_management.expiration import (  # noqa: E402
    process_expired_reservations,
    send_collection_reminders,
)


def main():
    try:
        with connect() as connection, connection.cursor() as cursor:
            expired = process_expired_reservations(cursor)
            reminders = send_collection_reminders(cursor)
            connection.commit()
    except Exception as exc:
        print(f"Reservation check failed: {exc}", file=sys.stderr)
        raise SystemExit(1)

    print(
        f"Expired {expired} reservation(s); "
        f"created {reminders} collection reminder(s)."
    )


if __name__ == "__main__":
    main()
