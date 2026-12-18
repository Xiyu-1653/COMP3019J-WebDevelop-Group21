# 分页查询读者通知、统计未读数、标记已读并查询关联预约的当前状态。
"""Reader-owned notification queries; reservation state is only read here."""

from app.db import connect

PAGE_SIZE = 20


# 从数据库统计当前读者的未读数，避免多个页面重复扣减。
def unread_count(reader_id):
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS unread FROM notification WHERE user_id = %s AND is_read = 0",
            (reader_id,),
        )
        return int(cursor.fetchone()["unread"])


# 页码无法转为整数时从第一页开始。
def _page_number(page):
    """Return a positive page. Invalid values start again at page 1."""
    try:
        number = int(page)
    except (TypeError, ValueError):
        return 1
    return number


# 按读者分页查询通知，结合当前预约状态判断取书提醒是否已过期。
def load_notices(reader_id, page=1):
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(is_read = 0), 0) AS unread "
            "FROM notification WHERE user_id = %s", (reader_id,),
        )
        summary = cursor.fetchone()
        pages = max(1, (int(summary["total"]) + PAGE_SIZE - 1) // PAGE_SIZE)
        # 将页码限制在有效范围内，空列表也保留第一页。
        page = min(max(1, _page_number(page)), pages)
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


# 只更新本人尚未读过的通知，重复点击不会改变已读结果。
def mark_read(reader_id, notification_id=None):
    """Mark this reader's notices read without touching the reservation.

    Repeating the action, or running it in two sessions, leaves each notice
    read once. Mark-all is one update of the rows that are unread when the
    statement runs. A notice committed after that statement stays unread.
    The unread total is always counted from the database.
    """
    with connect() as connection, connection.cursor() as cursor:
        if notification_id is not None:
            # 单条操作先检查归属，区分已经读过和找不到通知两种情况。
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


# 点击旧通知时重新查询本人的预约，避免继续显示过时的取书状态。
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
