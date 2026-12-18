"""FIFO queries for waiting reservations."""

# 预约的 5 种状态：排队中、待领取、已领取、已取消、已过期。
RESERVATION_STATUSES = ("waiting", "ready", "fulfilled", "cancelled", "expired")


def _escape_like(value):
    """Escape LIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# 新建一条排队中的预约（只填读者和书，状态默认 waiting、时间默认现在），返回新预约编号。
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


# 查某本书还在排队的预约，先预约的排前面；然后给每行标上队位（1、2、3……）。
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
    # 队位不存数据库，每次查出来现场按顺序编号。
    for position, row in enumerate(rows, start=1):
        row["queue_position"] = position
    return rows


# 按书名关键词搜出最多 50 本书，每本书后面挂上它自己的排队队伍。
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
    # 给每本搜到的书都查一下队伍，放进 queue_rows 里。
    for title in results:
        title["queue_rows"] = get_waiting_queue(cursor, title["title_id"])
    return results


# 查某个读者自己的全部预约（“我的预约”页用），未结束的排前面，排队中的顺便算出排第几。
def get_reader_reservations(cursor, reader_id):
    """Return a reader's reservations, open ones first, with queue positions."""
    # 排队中的预约算队位：同一本书、也是 waiting、排在我前面的人数 + 1；其他状态不需要队位（为空）。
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
    # 排序规则：还在进行中的（waiting/ready）排最前，同组里预约时间新的在前。
    return cursor.fetchall()


# 根据状态、书名、读者拼出历史页的筛选条件（WHERE 部分）和对应参数，给下面两个方法共用。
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
    # 有条件就用 AND 连起来；一个条件都没有就不加 WHERE。
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


# 按同样的筛选条件数一共有多少条预约记录，用来算总页数。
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


# 管理员历史页的分页查询：按筛选条件取出一页记录，最新的在前，并给每行编号（跨页接着数）。
def get_reservation_history(cursor, status=None, book=None, reader=None,
                            limit=200, offset=0):
    """Return one page of reservation records for the librarian history page.

    ``status`` filters by reservation status, ``book`` by book title and
    ``reader`` by username. Results are newest first. ``offset`` supports
    pagination, and ``row_number`` continues across pages.
    """
    # LEFT JOIN 让没分到副本的预约也保留（条形码为空）；LIMIT/OFFSET 是跳过前 offset 条、取 limit 条。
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
    # 序号从 offset + 1 开始：第 1 页是 1、2……，第 2 页从 11 开始，跨页连续。
    for position, row in enumerate(rows, start=offset + 1):
        row["row_number"] = position
    return rows


# 找某本书排队队伍的第一个（最早排队的 waiting 预约）；lock=True 时把这行锁住，防止别人同时改。
def get_first_waiting_reservation(cursor, title_id, lock=False):
    """Return the FIFO queue head, optionally locking it for an update."""
    query = """
        SELECT reservation_id, reader_id
        FROM reservation
        WHERE title_id = %s AND status = 'waiting'
        ORDER BY reserved_at, reservation_id
        LIMIT 1
    """
    # 要锁的话就在查询后面加上锁行的语句。
    if lock:
        query += " FOR UPDATE"
    cursor.execute(query, (title_id,))
    return cursor.fetchone()
