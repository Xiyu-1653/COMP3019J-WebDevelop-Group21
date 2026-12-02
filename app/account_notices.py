"""Reader-owned notification queries; reservation state is only read here."""

from common.db import connect

PAGE_SIZE = 20


def unread_count(reader_id):
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS unread FROM notification WHERE user_id = %s AND is_read = 0",
            (reader_id,),
        )
        return int(cursor.fetchone()["unread"])


def load_notices(reader_id, page=1):
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(is_read = 0), 0) AS unread "
            "FROM notification WHERE user_id = %s", (reader_id,),
        )
        summary = cursor.fetchone()
        pages = max(1, (int(summary["total"]) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(max(1, page), pages)
        cursor.execute(
            """
            SELECT n.notification_id, n.message, n.created_at, n.is_read,
                   r.reservation_id, r.title_id, r.collect_deadline, t.title,
                   CASE WHEN r.status = 'ready' AND r.collect_deadline <= NOW()
                        THEN 'expired' ELSE r.status END AS current_status
            FROM notification AS n
            LEFT JOIN reservation AS r ON r.reservation_id = n.reservation_id
                                      AND r.reader_id = n.user_id
            LEFT JOIN title AS t ON t.title_id = r.title_id
            WHERE n.user_id = %s
            ORDER BY n.created_at DESC, n.notification_id DESC
            LIMIT %s OFFSET %s
            """, (reader_id, PAGE_SIZE, (page - 1) * PAGE_SIZE),
        )
        return {"rows": cursor.fetchall(), "unread": int(summary["unread"]),
                "page": page, "pages": pages}


def mark_read(reader_id, notification_id=None):
    """Idempotently update only this reader's notices, never the reservation."""
    with connect() as connection, connection.cursor() as cursor:
        if notification_id is not None:
            cursor.execute(
                "SELECT notification_id FROM notification WHERE notification_id = %s AND user_id = %s",
                (notification_id, reader_id),
            )
            if cursor.fetchone() is None:
                raise LookupError("Notice not found")
            cursor.execute(
                "UPDATE notification SET is_read = 1 "
                "WHERE notification_id = %s AND user_id = %s AND is_read = 0",
                (notification_id, reader_id),
            )
        else:
            cursor.execute(
                "UPDATE notification SET is_read = 1 WHERE user_id = %s AND is_read = 0",
                (reader_id,),
            )
        connection.commit()


def notice_reservation(reader_id, notification_id):
    """Reload current details when a reader follows a notice, including old ones."""
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT n.notification_id, n.message, r.reservation_id, r.title_id,
                   r.collect_deadline, t.title,
                   CASE WHEN r.status = 'ready' AND r.collect_deadline <= NOW()
                        THEN 'expired' ELSE r.status END AS current_status
            FROM notification AS n
            JOIN reservation AS r ON r.reservation_id = n.reservation_id AND r.reader_id = n.user_id
            JOIN title AS t ON t.title_id = r.title_id
            WHERE n.notification_id = %s AND n.user_id = %s
            """, (notification_id, reader_id),
        )
        return cursor.fetchone()
