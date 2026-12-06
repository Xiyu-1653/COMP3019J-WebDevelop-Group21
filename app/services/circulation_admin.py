"""Librarian circulation records and assisted checkout/return operations."""

from app.db import connect
from app.services import circulation_service as service

PAGE_SIZE = 20
LOAN_STATUS = """CASE
    WHEN l.returned_at IS NOT NULL THEN 'returned'
    WHEN l.due_at < NOW() THEN 'overdue'
    ELSE 'borrowed' END"""


def load_records(reader_query="", book_query="", status="", page=1):
    """Filter all loans; returned overdue items are classified as returned."""
    reader_query = reader_query.strip()
    book_query = book_query.strip()
    if status not in ("borrowed", "overdue", "returned"):
        status = ""
    page = max(1, page or 1)
    conditions = []
    parameters = []
    if reader_query:
        escaped = reader_query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        conditions.append("(u.username LIKE %s ESCAPE '!' OR CAST(u.user_id AS CHAR) = %s)")
        parameters.extend(["%" + escaped + "%", reader_query])
    if book_query:
        escaped = book_query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        conditions.append("(t.title LIKE %s ESCAPE '!' OR c.barcode = %s)")
        parameters.extend(["%" + escaped + "%", book_query])
    if status:
        conditions.append("(" + LOAN_STATUS + ") = %s")
        parameters.append(status)
    where = ""
    if conditions:
        where = " WHERE " + " AND ".join(conditions)
    source = (" FROM loan AS l JOIN user AS u ON u.user_id = l.reader_id "
              "JOIN copy AS c USING (copy_id) JOIN title AS t USING (title_id)")
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS total" + source + where, tuple(parameters))
        total = cursor.fetchone()["total"]
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, total_pages)
        cursor.execute(
            "SELECT l.loan_id, u.user_id AS reader_id, u.username, t.title, c.barcode, "
            "l.borrowed_at, l.due_at, l.returned_at, " + LOAN_STATUS + " AS loan_status"
            + source + where + " ORDER BY l.borrowed_at DESC, l.loan_id DESC LIMIT %s OFFSET %s",
            tuple(parameters + [PAGE_SIZE, (page - 1) * PAGE_SIZE]),
        )
        loans = cursor.fetchall()
    return {"loans": loans, "reader_query": reader_query, "book_query": book_query,
            "status": status, "page": page, "total_pages": total_pages,
            "total_loans": total, "error": None}


def borrow_for_reader(reader_identifier, barcode, librarian_id):
    """Resolve an exact username first, then an exact numeric user ID."""
    identifier = reader_identifier.strip()
    if not identifier or not barcode.strip():
        raise service.DeskError("Enter a reader username or ID and a barcode.")
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT user_id FROM user WHERE role = 'reader' AND username = %s", (identifier,),
        )
        reader = cursor.fetchone()
        if reader is None and identifier.isascii() and identifier.isdigit():
            cursor.execute(
                "SELECT user_id FROM user WHERE role = 'reader' AND user_id = %s", (identifier,),
            )
            reader = cursor.fetchone()
    if reader is None:
        raise service.DeskError("No reader matches that exact username or user ID.")
    service.borrow(reader["user_id"], barcode.strip(), librarian_id)


def return_loan(loan_id, librarian_id):
    """Bind assistance to a specific loan, protecting later loans of the same copy."""
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT user_id FROM user WHERE user_id = %s AND role = 'librarian'", (librarian_id,),
        )
        if cursor.fetchone() is None:
            raise service.DeskError("A valid librarian account is required.")
        cursor.execute(
            "SELECT c.barcode FROM loan AS l JOIN copy AS c USING (copy_id) "
            "WHERE l.loan_id = %s AND l.returned_at IS NULL", (loan_id,),
        )
        loan = cursor.fetchone()
    if loan is None:
        raise service.DeskError("This loan has already been returned or does not exist.")
    return service.return_copy(loan["barcode"], loan_id=loan_id)
