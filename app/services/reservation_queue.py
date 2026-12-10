"""FIFO queries for waiting reservations."""

RESERVATION_STATUSES = ("waiting", "ready", "fulfilled", "cancelled", "expired")


def _escape_like(value):
    """Escape LIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def create_reservation(cursor, reader_id, title_id):
    """Insert a waiting reservation and return its ID.

    The caller owns the transaction. The unique open-reservation key rejects a
    second open reservation for the same reader and title.
    """
    cursor.execute(
        "INSERT INTO reservation (reader_id, title_id) VALUES (%s, %s)",
        (reader_id, title_id),
    )
    return cursor.lastrowid


def get_waiting_queue(cursor, title_id):
    """Return waiting reservations for a title, oldest first."""
    cursor.execute(
        """
        SELECT r.reservation_id, r.reader_id, u.username, u.reader_category,
               r.title_id, r.reserved_at
        FROM reservation AS r
        JOIN user AS u ON u.user_id = r.reader_id
        WHERE r.title_id = %s AND r.status = 'waiting'
        ORDER BY r.reserved_at, r.reservation_id
        """,
        (title_id,),
    )
    rows = cursor.fetchall()
    for position, row in enumerate(rows, start=1):
        row["queue_position"] = position
    return rows


def find_waiting_queues(cursor, keyword, limit=50):
    """Return titles whose name matches keyword, each with its waiting queue."""
    escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    cursor.execute(
        """
        SELECT title_id, title, author
        FROM title
        WHERE title LIKE %s
        ORDER BY title, title_id
        LIMIT %s
        """,
        (f"%{escaped}%", limit),
    )
    results = cursor.fetchall()
    for title in results:
        title["queue_rows"] = get_waiting_queue(cursor, title["title_id"])
    return results


def get_reader_reservations(cursor, reader_id):
    """Return a reader's reservations, open ones first, with queue positions."""
    cursor.execute(
        """
        SELECT r.reservation_id, r.title_id, t.title, t.author,
               r.status, r.reserved_at, r.collect_deadline,
               CASE
                   WHEN r.status = 'waiting' THEN (
                       SELECT COUNT(*) + 1
                       FROM reservation AS ahead
                       WHERE ahead.title_id = r.title_id
                         AND ahead.status = 'waiting'
                         AND (ahead.reserved_at < r.reserved_at
                              OR (ahead.reserved_at = r.reserved_at
                                  AND ahead.reservation_id < r.reservation_id))
                   )
                   ELSE NULL
               END AS queue_position
        FROM reservation AS r
        JOIN title AS t ON t.title_id = r.title_id
        WHERE r.reader_id = %s
        ORDER BY (r.status IN ('waiting', 'ready')) DESC,
                 r.reserved_at DESC, r.reservation_id DESC
        """,
        (reader_id,),
    )
    return cursor.fetchall()


def _history_filters(status, book, reader):
    """Build the WHERE clause shared by history and count queries."""
    clauses = []
    params = []
    if status in RESERVATION_STATUSES:
        clauses.append("r.status = %s")
        params.append(status)
    if book:
        clauses.append("t.title LIKE %s")
        params.append(f"%{_escape_like(book)}%")
    if reader:
        clauses.append("u.username LIKE %s")
        params.append(f"%{_escape_like(reader)}%")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def count_reservations(cursor, status=None, book=None, reader=None):
    """Count reservation records that match the history filters."""
    where, params = _history_filters(status, book, reader)
    cursor.execute(
        f"""
        SELECT COUNT(*) AS total
        FROM reservation AS r
        JOIN user AS u ON u.user_id = r.reader_id
        JOIN title AS t ON t.title_id = r.title_id
        {where}
        """,
        params,
    )
    return cursor.fetchone()["total"]


def get_reservation_history(cursor, status=None, book=None, reader=None,
                            limit=200, offset=0):
    """Return one page of reservation records for the librarian history page.

    ``status`` filters by reservation status, ``book`` by book title and
    ``reader`` by username. Results are newest first. ``offset`` supports
    pagination, and ``row_number`` continues across pages.
    """
    where, params = _history_filters(status, book, reader)
    cursor.execute(
        f"""
        SELECT r.reservation_id, r.status, r.reader_id, u.username,
               r.title_id, t.title, r.reserved_at, r.collect_deadline,
               r.allocated_copy_id, c.barcode AS copy_barcode
        FROM reservation AS r
        JOIN user AS u ON u.user_id = r.reader_id
        JOIN title AS t ON t.title_id = r.title_id
        LEFT JOIN copy AS c ON c.copy_id = r.allocated_copy_id
        {where}
        ORDER BY r.reserved_at DESC, r.reservation_id DESC
        LIMIT %s OFFSET %s
        """,
        params + [limit, offset],
    )
    rows = cursor.fetchall()
    for position, row in enumerate(rows, start=offset + 1):
        row["row_number"] = position
    return rows


def get_first_waiting_reservation(cursor, title_id, lock=False):
    """Return the FIFO queue head, optionally locking it for an update."""
    query = """
        SELECT reservation_id, reader_id
        FROM reservation
        WHERE title_id = %s AND status = 'waiting'
        ORDER BY reserved_at, reservation_id
        LIMIT 1
    """
    if lock:
        query += " FOR UPDATE"
    cursor.execute(query, (title_id,))
    return cursor.fetchone()
