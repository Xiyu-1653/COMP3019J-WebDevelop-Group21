"""Expire uncollected reservations and pass copies to the next reader."""

from app.services.reservation_queue import get_first_waiting_reservation

REMINDER_MESSAGE = "Your reserved copy must be collected within 24 hours."


def process_expired_reservations(cursor, whole_day=False):
    #找出已经过了领取截止时间、还没来拿的“待领取”预约，把它们标成“已过期”并通知读者；
    # 然后把这本副本交给下一个排队的人，没人排队就放回架上可借。
    """Expire overdue reservations and pass copies along in FIFO order.

    By default only deadlines that have already passed are expired. With
    ``whole_day=True``, every ready reservation whose deadline date is today
    or earlier is expired, including later tonight. The daily 23:00 script
    uses this so a single run handles all of that day's expirations.

    Returns the number expired. The caller owns the transaction.
    """
    cursor.execute(
        "SELECT config_value FROM system_config "
        "WHERE config_key = 'collection_window_days'"
    )
    config = cursor.fetchone()
    if config is None:
        raise ValueError("Missing collection_window_days configuration.")
    collection_days = int(config["config_value"])  #过期条件

    deadline_filter = (
        "DATE(collect_deadline) <= CURDATE()"
        if whole_day
        else "collect_deadline <= NOW()"  #查出所有过期预约锁住
    )
    cursor.execute(
        f"""
        SELECT reservation_id, reader_id, title_id, allocated_copy_id
        FROM reservation
        WHERE status = 'ready' AND {deadline_filter}
        ORDER BY collect_deadline, reservation_id
        FOR UPDATE
        """
    )
    expired = cursor.fetchall()

    for reservation in expired:  #把过期的预约标成已过期，通知读者，然后把副本交给下一个排队的人，没人排队就放回架上可借
        cursor.execute(
            """
            UPDATE reservation
            SET status = 'expired', allocated_copy_id = NULL,
                collect_deadline = NULL
            WHERE reservation_id = %s
            """,
            (reservation["reservation_id"],),
        )
        cursor.execute(
            """
            INSERT INTO notification (user_id, reservation_id, message)
            VALUES (%s, %s, %s)
            """,
            (
                reservation["reader_id"],
                reservation["reservation_id"],
                "Your reservation has expired because it was not collected in time.",
            ),
        )

        next_reservation = get_first_waiting_reservation(  #看有没有下一个排队的
            cursor, reservation["title_id"], lock=True  #取出过期预约原来站着的副本
        )
        copy_id = reservation["allocated_copy_id"]  #如果没人排队就改回avalible
        if next_reservation is None:
            cursor.execute(
                "UPDATE copy SET status = 'available' WHERE copy_id = %s",
                (copy_id,),
            )
            continue

        cursor.execute(  #如果有人排队就把书给下一位
            """
            UPDATE reservation
            SET status = 'ready', allocated_copy_id = %s,
                collect_deadline = DATE_ADD(NOW(), INTERVAL %s DAY)
            WHERE reservation_id = %s
            """,
            (copy_id, collection_days, next_reservation["reservation_id"]),
        )
        cursor.execute(
            "UPDATE copy SET status = 'reserved' WHERE copy_id = %s", (copy_id,)
        )
        cursor.execute(
            """
            INSERT INTO notification (user_id, reservation_id, message)
            VALUES (%s, %s, %s)
            """,
            (
                next_reservation["reader_id"],
                next_reservation["reservation_id"],
                "Your reserved copy is ready for collection.",
            ),
        )

    return len(expired)


def send_collection_reminders(cursor):  #即将到期提醒
    """Create a reminder for ready reservations due within 24 hours.

    Returns the number of reminders created. The caller owns the transaction.  #找出所有截止时间在24小时内的预约，给他们发提醒通知
    """
    cursor.execute(
        """
        SELECT reservation_id, reader_id
        FROM reservation
        WHERE status = 'ready'
          AND collect_deadline > NOW()
          AND collect_deadline <= DATE_ADD(NOW(), INTERVAL 1 DAY)
        ORDER BY collect_deadline, reservation_id
        FOR UPDATE
        """
    )
    due_soon = cursor.fetchall()

    created = 0
    for reservation in due_soon:  #逐条检查是否已经提醒
        cursor.execute(
            """
            SELECT 1 FROM notification
            WHERE reservation_id = %s AND message = %s
            LIMIT 1
            """,
            (reservation["reservation_id"], REMINDER_MESSAGE),
        )
        if cursor.fetchone() is not None:  
            continue
        cursor.execute(  #发提醒并计数
            """
            INSERT INTO notification (user_id, reservation_id, message)
            VALUES (%s, %s, %s)
            """,
            (
                reservation["reader_id"],
                reservation["reservation_id"],
                REMINDER_MESSAGE,
            ),
        )
        created += 1

    return created
