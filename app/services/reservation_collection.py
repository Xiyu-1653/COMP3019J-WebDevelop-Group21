"""Handle a reader collecting or cancelling a reservation."""

from app.services.reservation_allocation import allocate_available_copy
from app.services.reservation_expiration import (
    process_expired_reservations,
    send_collection_reminders,
)


class ReservationError(Exception):
    """A reservation could not be collected, cancelled or extended."""


def collect_reservation(cursor, reservation_id, librarian_id, loan_days=None):  #调用collect_with_cursor(cursor, reservation_id, librarian_id)来完成借书
    """Compatibility entry point; the reader category determines the loan period."""
    from app.services.circulation_collection import collect_with_cursor
    from app.services.circulation_service import DeskError

    process_expired_reservations(cursor)
    send_collection_reminders(cursor)
    try:
        return collect_with_cursor(cursor, reservation_id, librarian_id)
    except DeskError as exc:
        raise ReservationError(str(exc)) from exc


def _lock_reservation(cursor, reservation_id):  #查预约编号并上锁
    cursor.execute(
        """
        SELECT reservation_id, reader_id, status, allocated_copy_id
        FROM reservation
        WHERE reservation_id = %s
        FOR UPDATE
        """,
        (reservation_id,),
    )
    reservation = cursor.fetchone()
    if reservation is None:
        raise ReservationError("That reservation does not exist.")
    return reservation


def _cancel_locked(cursor, reservation):  #处理预约取消
    """Cancel a locked reservation and release or pass on its copy."""
    if reservation["status"] not in ("waiting", "ready"):
        raise ReservationError("This reservation can no longer be cancelled.")  #看能不能取消

    copy_id = reservation["allocated_copy_id"]  #如果不是none(ready的预约)被取消，获取分配的副本ID
    if copy_id is not None:
        cursor.execute(
            "SELECT status FROM copy WHERE copy_id = %s FOR UPDATE",
            (copy_id,),
        )
        copy = cursor.fetchone()
        if copy is None:
            raise ReservationError("The allocated copy no longer exists.")
        if copy["status"] != "reserved":
            raise ReservationError("The allocated copy is not reserved.")

    cursor.execute(  #改成已取消状态
        """
        UPDATE reservation
        SET status = 'cancelled', allocated_copy_id = NULL,
            collect_deadline = NULL
        WHERE reservation_id = %s
        """,
        (reservation["reservation_id"],),
    )

    if copy_id is not None:  #如果是ready的有副本，把副本释放给下一个预约或者变成available
        cursor.execute(
            "UPDATE copy SET status = 'available' WHERE copy_id = %s",
            (copy_id,),
        )
        allocate_available_copy(cursor, copy_id)


def cancel_reservation(cursor, reservation_id, reader_id):  #读者自己取消预约
    """Cancel one of the reader's waiting or ready reservations.

    The caller owns the transaction. A ready reservation releases its copy:
    the copy is passed to the next waiting reservation, or becomes available.
    """
    reservation = _lock_reservation(cursor, reservation_id)
    if reservation["reader_id"] != reader_id:  #核对是不是本人
        raise ReservationError("You can only cancel your own reservations.")
    _cancel_locked(cursor, reservation)  #交给上面那个方法执行取消


def cancel_reservation_as_librarian(cursor, reservation_id):  #管理员取消
    """Cancel any reader's waiting or ready reservation."""
    _cancel_locked(cursor, _lock_reservation(cursor, reservation_id))


def extend_collection_deadline(cursor, reservation_id, days):  #管理员延期
    """Extend a ready reservation's deadline and notify the reader.

    Returns the new deadline. The caller owns the transaction.
    """
    if days < 1 or days > 30:  #检查延期天数是否合法
        raise ReservationError("Choose between 1 and 30 extra days.")

    cursor.execute(  #查出预约并锁住确认能延期
        """
        SELECT reader_id, status, collect_deadline
        FROM reservation
        WHERE reservation_id = %s
        FOR UPDATE
        """,
        (reservation_id,),
    )
    reservation = cursor.fetchone()
    if reservation is None:
        raise ReservationError("That reservation does not exist.")
    if reservation["status"] != "ready" or reservation["collect_deadline"] is None:
        raise ReservationError("Only a ready reservation can be extended.")

    cursor.execute(  #后推截止日期
        """
        UPDATE reservation
        SET collect_deadline = DATE_ADD(collect_deadline, INTERVAL %s DAY)
        WHERE reservation_id = %s
        """,
        (days, reservation_id),
    )
    cursor.execute(  #重读截止日期确认
        "SELECT collect_deadline FROM reservation WHERE reservation_id = %s",
        (reservation_id,),
    )
    new_deadline = cursor.fetchone()["collect_deadline"]
    cursor.execute(  #给读者发通知
        """
        INSERT INTO notification (user_id, reservation_id, message)
        VALUES (%s, %s, %s)
        """,
        (
            reservation["reader_id"],
            reservation_id,
            f"Your collection deadline has been extended to {new_deadline}.",
        ),
    )
    return new_deadline
