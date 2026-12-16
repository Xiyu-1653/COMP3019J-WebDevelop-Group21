"""Borrowing services called by the shared circulation desk."""

from app.db import connect
from app.services.circulation_transactions import transaction
from app.services.circulation_fees import generate_overdue_fees
from app.services.reservation_allocation import allocate_available_copy

LOAN_RULES = {
    "undergraduate": (14, 5),
    "postgraduate": (30, 10),
    "teaching_staff": (60, 10),
}


# Use the database calendar for both the eligibility window and the due-time cap.
GRADUATION_FIELDS = """
    CASE WHEN u.reader_category IN ('undergraduate', 'postgraduate')
         THEN DATEDIFF(u.graduation_date, CURDATE()) END AS graduation_days,
    TIMESTAMP(u.graduation_date, '23:59:59') AS graduation_deadline
"""
GRADUATION_BLOCK = "Borrowing and renewal stop 14 days before graduation."


class DeskError(Exception):
    """A business rule prevented the requested operation."""


def _lock_reader(cursor, reader_id):
    """Serialize checkouts for one reader before locking any requested copy."""
    cursor.execute(
        "SELECT user_id FROM user WHERE user_id = %s AND role = 'reader' FOR UPDATE",
        (reader_id,),
    )
    if cursor.fetchone() is None:
        raise DeskError("Please select a valid reader.")


def _lock_copy(cursor, barcode):
    cursor.execute(
        "SELECT copy_id, title_id, status FROM copy WHERE barcode = %s FOR UPDATE",
        (barcode,),
    )
    copy = cursor.fetchone()
    if copy is None:
        raise DeskError("No item was found with that barcode.")
    return copy


def borrow(reader_id, barcode, librarian_id):
    """Issue an item and update its status in one transaction."""
    with transaction(connect) as (connection, cursor):
        cursor.execute(
            "SELECT user_id FROM user WHERE user_id = %s AND role = 'librarian'",
            (librarian_id,),
        )
        librarian = cursor.fetchone()
        if librarian is None:
            raise DeskError("A valid librarian account is required to issue an item.")
        _lock_reader(cursor, reader_id)
        copy = _lock_copy(cursor, barcode)
        _issue_loan(cursor, reader_id, librarian_id, copy)
        connection.commit()


def return_copy(barcode, reader_id=None, loan_id=None):
    """Close the item's loan and update its status in one transaction."""
    with transaction(connect) as (connection, cursor):
        copy = _lock_copy(cursor, barcode)
        if reader_id is not None:
            cursor.execute(
                "SELECT reader_id FROM loan WHERE copy_id = %s "
                "AND returned_at IS NULL FOR UPDATE", (copy["copy_id"],)
            )
            loan = cursor.fetchone()
            if loan is None or loan["reader_id"] != reader_id:
                raise DeskError("You can only return your own active loans.")
        if loan_id is not None:
            cursor.execute(
                "SELECT loan_id FROM loan WHERE copy_id = %s "
                "AND returned_at IS NULL FOR UPDATE", (copy["copy_id"],)
            )
            active_loan = cursor.fetchone()
            if active_loan is None or active_loan["loan_id"] != loan_id:
                raise DeskError("This loan has already been returned. Refresh the records.")
        reservation_id = _close_loan(cursor, copy)
        generate_overdue_fees(cursor, copy["copy_id"])
        connection.commit()
    return reservation_id


def _ready_reservation(cursor, copy_id, reader_id):
    """Return this reader's ready reservation for a reserved copy, if any."""
    cursor.execute(
        "SELECT reservation_id FROM reservation "
        "WHERE allocated_copy_id = %s AND reader_id = %s "
        "AND status = 'ready' AND collect_deadline > NOW() FOR UPDATE",
        (copy_id, reader_id),
    )
    row = cursor.fetchone()
    return row["reservation_id"] if row else None


def _issue_loan(cursor, reader_id, librarian_id, copy, required_status="available"):
    cursor.execute(
        f"SELECT reader_category, {GRADUATION_FIELDS} FROM user AS u "
        "WHERE user_id = %s AND role = 'reader' FOR UPDATE",
        (reader_id,),
    )
    reader = cursor.fetchone()
    if reader is None:
        raise DeskError("Please select a valid reader.")
    remaining = reader.get("graduation_days")
    if remaining is not None and remaining <= 14:
        raise DeskError(GRADUATION_BLOCK)

    # A reserved copy can be issued through the normal borrow flow when it is
    # this reader's own ready reservation. The loan is the pickup record, so
    # the reservation is completed after the loan is inserted.
    reservation_id = None
    if copy["status"] == "reserved" and required_status == "available":
        reservation_id = _ready_reservation(cursor, copy["copy_id"], reader_id)

    if copy["status"] != required_status and reservation_id is None:
        raise DeskError("This item is currently unavailable for checkout.")

    cursor.execute(
        """
        SELECT c.title_id, l.due_at < NOW() AS overdue
        FROM loan AS l JOIN copy AS c USING (copy_id)
        WHERE l.reader_id = %s AND l.returned_at IS NULL FOR UPDATE
        """,
        (reader_id,),
    )
    active_loans = cursor.fetchall()
    if any(loan["overdue"] for loan in active_loans):
        raise DeskError("This reader has overdue loans and cannot borrow another item.")

    cursor.execute(
        """
        SELECT 1 FROM fee AS f JOIN loan AS l USING (loan_id)
        WHERE l.reader_id = %s AND f.status = 'unpaid' LIMIT 1
        """,
        (reader_id,),
    )
    if cursor.fetchone():
        raise DeskError("This reader has unpaid fees and cannot borrow another item.")

    days, limit = LOAN_RULES[reader["reader_category"]]
    active_titles = {loan["title_id"] for loan in active_loans}
    if len(active_titles | {copy["title_id"]}) > limit:
        raise DeskError(f"This reader has reached the borrowing limit of {limit} distinct titles.")

    # A normal checkout on graduation day would end before 23:59:59.
    capped = remaining is not None and remaining < days
    due_sql = "%s" if capped else "DATE_ADD(NOW(), INTERVAL %s DAY)"
    cursor.execute(
        f"""
        INSERT INTO loan (reader_id, copy_id, librarian_id, due_at)
        VALUES (%s, %s, %s, {due_sql})
        """,
        (reader_id, copy["copy_id"], librarian_id, reader["graduation_deadline"] if capped else days),
    )
    loan_id = cursor.lastrowid
    cursor.execute(
        "UPDATE copy SET status = 'borrowed' WHERE copy_id = %s",
        (copy["copy_id"],),
    )
    if reservation_id is not None:
        cursor.execute(
            "UPDATE reservation SET status = 'fulfilled', allocated_copy_id = NULL, "
            "collect_deadline = NULL WHERE reservation_id = %s",
            (reservation_id,),
        )
    return loan_id


def _close_loan(cursor, copy):
    if copy["status"] != "borrowed":
        raise DeskError("This item is not currently on loan.")
    cursor.execute(
        """
        UPDATE loan SET returned_at = NOW()
        WHERE copy_id = %s AND returned_at IS NULL
        """,
        (copy["copy_id"],),
    )
    if cursor.rowcount != 1:
        raise DeskError("No active loan was found for this item.")
    cursor.execute(
        "UPDATE copy SET status = 'available' WHERE copy_id = %s",
        (copy["copy_id"],),
    )

    # Allocation uses the same cursor so the return and reservation commit together.
    return allocate_available_copy(cursor, copy["copy_id"])


def self_borrow(reader_id, barcode, title_id=None):
    """Issue to the signed-in reader; optionally verify the source title page."""
    with transaction(connect) as (connection, cursor):
        _lock_reader(cursor, reader_id)
        copy = _lock_copy(cursor, barcode)
        if title_id is not None and copy["title_id"] != title_id:
            raise DeskError("This copy does not belong to the selected title.")
        loan_id = _issue_loan(cursor, reader_id, None, copy)
        cursor.execute("SELECT due_at FROM loan WHERE loan_id = %s", (loan_id,))
        loan = cursor.fetchone()
        connection.commit()
        return loan["due_at"]


def reader_desk_context(reader_id, query=""):
    """Search physical copies and show only this reader's active loans."""
    query = query.strip()
    copies = []
    with connect() as connection, connection.cursor() as cursor:
        if query:
            keyword = "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            cursor.execute(
                "SELECT c.barcode, c.status, c.location, t.title, t.author "
                "FROM copy AS c JOIN title AS t USING (title_id) "
                "WHERE c.barcode = %s OR t.title LIKE %s ESCAPE '!' "
                "OR t.author LIKE %s ESCAPE '!' "
                "ORDER BY (c.barcode = %s) DESC, t.title, c.barcode LIMIT 51",
                (query, keyword, keyword, query),
            )
            copies = cursor.fetchall()
        cursor.execute(
            "SELECT l.loan_id, c.barcode, t.title, l.borrowed_at, l.due_at "
            "FROM loan AS l JOIN copy AS c USING (copy_id) "
            "JOIN title AS t USING (title_id) "
            "WHERE l.reader_id = %s AND l.returned_at IS NULL "
            "ORDER BY l.due_at, l.loan_id", (reader_id,),
        )
        loans = cursor.fetchall()
    return {"query": query, "copies": copies[:50], "truncated": len(copies) > 50,
            "loans": loans, "error": None}
