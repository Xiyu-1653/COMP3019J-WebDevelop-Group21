"""Reservation checkout using the same eligibility rules as ordinary loans."""

from app.db import connect
from app.services.circulation_transactions import transaction
from app.services.circulation_service import DeskError, _issue_loan


def collect_with_cursor(cursor, reservation_id, librarian_id):
    """Caller owns the transaction; never trust a form-supplied loan period."""
    cursor.execute(
        "SELECT user_id FROM user WHERE user_id = %s AND role = 'librarian'",
        (librarian_id,),
    )
    if cursor.fetchone() is None:
        raise DeskError("A valid librarian account is required.")

    cursor.execute(
        "SELECT reader_id, allocated_copy_id FROM reservation "
        "WHERE reservation_id = %s AND status = 'ready' "
        "AND collect_deadline > NOW() FOR UPDATE",
        (reservation_id,),
    )
    reservation = cursor.fetchone()
    if reservation is None:
        raise DeskError("This reservation is no longer ready for collection.")

    cursor.execute(
        "SELECT copy_id, title_id, status FROM copy WHERE copy_id = %s FOR UPDATE",
        (reservation["allocated_copy_id"],),
    )
    copy = cursor.fetchone()
    if copy is None:
        raise DeskError("The reserved copy no longer exists.")
    loan_id = _issue_loan(
        cursor, reservation["reader_id"], librarian_id, copy,
        required_status="reserved",
    )
    cursor.execute(
        "UPDATE reservation SET status = 'fulfilled', allocated_copy_id = NULL, "
        "collect_deadline = NULL WHERE reservation_id = %s",
        (reservation_id,),
    )
    return loan_id


def collect(reservation_id, librarian_id):
    with transaction(connect) as (connection, cursor):
        loan_id = collect_with_cursor(cursor, reservation_id, librarian_id)
        connection.commit()
        return loan_id
