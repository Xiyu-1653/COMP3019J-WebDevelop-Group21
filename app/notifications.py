"""Notification queries for the user menu and the message inbox."""

from common.db import connect

INBOX_LIMIT = 100


def unread_count(user_id):
    """Return the number of unread messages, or 0 if the database is down."""
    try:
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS unread FROM notification "
                "WHERE user_id = %s AND is_read = 0",
                (user_id,),
            )
            row = cursor.fetchone()
            return int(row["unread"]) if row else 0
    except Exception:
        # The page must still render when the database is unavailable.
        return 0


def load_inbox(user_id, limit=INBOX_LIMIT):
    """Return the user's messages and mark them as read.

    The caller renders the returned rows, so unread state is captured before
    the update; the menu on the same response already sees zero unread.
    """
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT n.notification_id, n.message, n.created_at, n.is_read,
                   r.status AS reservation_status, t.title
            FROM notification AS n
            LEFT JOIN reservation AS r ON r.reservation_id = n.reservation_id
            LEFT JOIN title AS t ON t.title_id = r.title_id
            WHERE n.user_id = %s
            ORDER BY n.created_at DESC, n.notification_id DESC
            LIMIT %s
            """,
            (user_id, limit),
        )
        rows = cursor.fetchall()
        cursor.execute(
            "UPDATE notification SET is_read = 1 "
            "WHERE user_id = %s AND is_read = 0",
            (user_id,),
        )
        connection.commit()
    return rows
