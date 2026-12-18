"""Catalogue queries and inventory writes for the ``title`` and ``copy`` tables.

Functions follow the project convention used by ``reservation_management``:
each one receives an open ``DictCursor``. Read functions return plain dicts;
write functions raise :class:`CatalogueError` on invalid input. The caller owns
the connection and any transaction, so these functions never open or close
connections themselves.
"""

from __future__ import annotations

import re

# 核心 SQL 片段：算每本书的可借数和总数，被多处查询复用。
_TITLE_AGGREGATE_SELECT = """
    SELECT t.title_id, t.isbn, t.title, t.author, t.category,
           t.description, t.has_digital_version, t.created_at,
           t.cover_url,
           COALESCE(SUM(c.status = 'available'), 0) AS available_copies,
           COUNT(c.copy_id) AS total_copies
    FROM title AS t
    LEFT JOIN copy AS c USING (title_id)
"""


# 返回所有书（含可借数/总数），最新在前。
def get_all_titles(cursor):
    cursor.execute(
        _TITLE_AGGREGATE_SELECT
        + " GROUP BY t.title_id ORDER BY t.created_at DESC, t.title_id DESC"
    )
    return cursor.fetchall()


# 按 title_id 返回一本书（含可借数/总数），不存在返回 None。
def get_title(cursor, title_id):
    cursor.execute(
        _TITLE_AGGREGATE_SELECT + " WHERE t.title_id = %s GROUP BY t.title_id",
        (title_id,),
    )
    return cursor.fetchone()


# 返回某本书的全部实体副本（条码/状态/位置）。
def get_copies_for_title(cursor, title_id):
    cursor.execute(
        "SELECT copy_id, title_id, barcode, status, location "
        "FROM copy WHERE title_id = %s ORDER BY copy_id",
        (title_id,),
    )
    return cursor.fetchall()


# 只数 status='available' 的副本数。
def count_available_copies(cursor, title_id):
    cursor.execute(
        "SELECT COUNT(*) AS available_copies FROM copy "
        "WHERE title_id = %s AND status = 'available'",
        (title_id,),
    )
    row = cursor.fetchone()
    return row["available_copies"] if row else 0


# 返回目录里书的总数。
def count_titles(cursor):
    cursor.execute("SELECT COUNT(*) AS total FROM title")
    return cursor.fetchone()["total"]


# ---------------------------------------------------------------------------
# Browse helpers used by the catalogue page and homepage.
# ---------------------------------------------------------------------------

_SEARCH_FIELDS = ("all", "title", "author", "isbn")


# 返回去重后的分类列表，按字母排序。
def get_categories(cursor):
    cursor.execute("SELECT DISTINCT category FROM title ORDER BY category")
    return [row["category"] for row in cursor.fetchall()]


# 返回最新添加的几本书（首页用）。
def get_recently_added(cursor, limit=6):
    cursor.execute(
        _TITLE_AGGREGATE_SELECT
        + " GROUP BY t.title_id ORDER BY t.created_at DESC, t.title_id DESC LIMIT %s",
        (limit,),
    )
    return cursor.fetchall()


# 返回借阅次数最多的书（跨模块读 loan 表）。
def get_frequently_borrowed(cursor, limit=6):
    cursor.execute(
        """
        SELECT t.title_id, t.title, t.author, t.category, t.cover_url,
               COUNT(l.loan_id) AS borrow_count
        FROM loan AS l
        JOIN copy AS c ON c.copy_id = l.copy_id
        JOIN title AS t ON t.title_id = c.title_id
        GROUP BY t.title_id
        ORDER BY borrow_count DESC, t.title_id
        LIMIT %s
        """,
        (limit,),
    )
    return cursor.fetchall()


# 转义 %、_ 和反斜杠，让用户输入按字面匹配。
def _escape_like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# 去掉 ISBN 里的空格和连字符。
def _normalise_isbn(value):
    return re.sub(r"[\s-]+", "", value or "")


# 拼搜索的 WHERE 条件和参数（参数化，防注入）。
def _build_filters(q=None, field="all", category=None, available_only=False):
    clauses = []
    params = []
    if q:
        raw_pattern = f"%{_escape_like(q)}%"
        isbn_pattern = f"%{_escape_like(_normalise_isbn(q))}%"
        if field == "title":
            clauses.append("t.title LIKE %s")
            params.append(raw_pattern)
        elif field == "author":
            clauses.append("t.author LIKE %s")
            params.append(raw_pattern)
        elif field == "isbn":
            clauses.append("t.isbn LIKE %s")
            params.append(isbn_pattern)
        else:  # "all": title or author (raw) or ISBN (hyphen-insensitive)
            clauses.append(
                "(t.title LIKE %s OR t.author LIKE %s OR t.isbn LIKE %s)"
            )
            params.extend([raw_pattern, raw_pattern, isbn_pattern])
    if category:
        clauses.append("t.category = %s")
        params.append(category)
    if available_only:
        clauses.append(
            "EXISTS (SELECT 1 FROM copy AS av "
            "WHERE av.title_id = t.title_id AND av.status = 'available')"
        )
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


# 返回一页匹配搜索/筛选条件的书。
def search_titles(
    cursor,
    *,
    q=None,
    field="all",
    category=None,
    available_only=False,
    limit=12,
    offset=0,
):
    """Return one page of titles matching the search and filter conditions."""
    where, params = _build_filters(q, field, category, available_only)
    cursor.execute(
        _TITLE_AGGREGATE_SELECT
        + where
        + " GROUP BY t.title_id"
        + " ORDER BY t.created_at DESC, t.title_id DESC"
        + " LIMIT %s OFFSET %s",
        params + [limit, offset],
    )
    return cursor.fetchall()


# 返回匹配搜索/筛选条件的总数（用于分页）。
def count_titles_matching(
    cursor, *, q=None, field="all", category=None, available_only=False
):
    """Return the number of titles matching the search and filter conditions."""
    where, params = _build_filters(q, field, category, available_only)
    cursor.execute("SELECT COUNT(*) AS total FROM title AS t" + where, params)
    return cursor.fetchone()["total"]


# ---------------------------------------------------------------------------
# Inventory writes (librarian add/edit title, register copy, change status).
# ---------------------------------------------------------------------------

# 副本的六种状态。
COPY_STATUSES = ("available", "borrowed", "reserved", "damaged", "lost", "under_repair")

# Statuses a librarian may set directly on an idle copy. ``borrowed`` and
# ``reserved`` are owned by the Borrowing and Reservation modules and are never
# set from the catalogue inventory page.
# 馆员能直接设置的四种空闲状态（borrowed/reserved 归别的模块管）。
INVENTORY_STATUSES = ("available", "damaged", "lost", "under_repair")


# catalogue 写入被校验或业务规则拒绝时抛出的异常。
class CatalogueError(Exception):
    """A catalogue write was refused by validation or a business rule."""


# 必填校验：空值抛 CatalogueError。
def _require(value, label):
    value = (value or "").strip()
    if not value:
        raise CatalogueError(f"{label} is required.")
    return value


# 可选字段去空格，空值返回 None。
def _clean_optional(value):
    value = (value or "").strip()
    return value or None


# 按状态给默认位置（损坏/维修→Repair room，丢失→Missing）。
def _default_location(status):
    if status in ("damaged", "under_repair"):
        return "Repair room"
    if status == "lost":
        return "Missing"
    return None


# 生成下一个 KB-XXXX 条码。
def _next_barcode(cursor):
    cursor.execute(
        "SELECT MAX(CAST(SUBSTRING(barcode, 4) AS UNSIGNED)) AS n "
        "FROM copy WHERE barcode REGEXP '^KB-[0-9]+$'"
    )
    row = cursor.fetchone()
    current = row["n"] if row and row["n"] is not None else 0
    return f"KB-{int(current) + 1:04d}"


# 新增一本书：ISBN 规范化并查重。
def create_title(
    cursor,
    *,
    isbn,
    title,
    author,
    category,
    description=None,
    has_digital_version=False,
    cover_url=None,
):
    """Insert a title and return its new ``title_id``."""
    isbn = _require(_normalise_isbn(isbn), "ISBN")
    title = _require(title, "Title")
    author = _require(author, "Author")
    category = _require(category, "Category")
    description = _clean_optional(description)
    cover_url = _clean_optional(cover_url)

    cursor.execute("SELECT 1 FROM title WHERE isbn = %s LIMIT 1", (isbn,))
    if cursor.fetchone() is not None:
        raise CatalogueError("A title with that ISBN already exists.")

    cursor.execute(
        """
        INSERT INTO title (isbn, title, author, category, description,
                           has_digital_version, cover_url)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (isbn, title, author, category, description,
         bool(has_digital_version), cover_url),
    )
    return cursor.lastrowid


# 编辑一本书：FOR UPDATE 锁行并查重（排除自己）。
def update_title(
    cursor,
    title_id,
    *,
    isbn,
    title,
    author,
    category,
    description=None,
    has_digital_version=False,
    cover_url=None,
):
    """Update an existing title. Raises ``CatalogueError`` if it does not exist."""
    isbn = _require(_normalise_isbn(isbn), "ISBN")
    title = _require(title, "Title")
    author = _require(author, "Author")
    category = _require(category, "Category")
    description = _clean_optional(description)
    cover_url = _clean_optional(cover_url)

    cursor.execute(
        "SELECT title_id FROM title WHERE title_id = %s FOR UPDATE", (title_id,)
    )
    if cursor.fetchone() is None:
        raise CatalogueError("That title does not exist.")

    cursor.execute(
        "SELECT 1 FROM title WHERE isbn = %s AND title_id <> %s LIMIT 1",
        (isbn, title_id),
    )
    if cursor.fetchone() is not None:
        raise CatalogueError("A title with that ISBN already exists.")

    cursor.execute(
        """
        UPDATE title
        SET isbn = %s, title = %s, author = %s, category = %s,
            description = %s, has_digital_version = %s, cover_url = %s
        WHERE title_id = %s
        """,
        (isbn, title, author, category, description,
         bool(has_digital_version), cover_url, title_id),
    )


# 按书名找 title_id（大小写不敏感）。
def find_title_id_by_name(cursor, name):
    name = (name or "").strip()
    if not name:
        return None
    cursor.execute(
        "SELECT title_id FROM title WHERE title = %s ORDER BY title_id LIMIT 1",
        (name,),
    )
    row = cursor.fetchone()
    return row["title_id"] if row else None


# 注册一个实体副本：条码留空自动生成并查重。
def create_copy(cursor, *, title_id, barcode, status="available", location=None):
    if status not in INVENTORY_STATUSES:
        raise CatalogueError("Invalid copy status.")
    barcode = (barcode or "").strip()
    if not barcode:
        barcode = _next_barcode(cursor)
    location = _clean_optional(location) or _default_location(status)

    cursor.execute("SELECT title_id FROM title WHERE title_id = %s", (title_id,))
    if cursor.fetchone() is None:
        raise CatalogueError("That title does not exist.")

    cursor.execute("SELECT 1 FROM copy WHERE barcode = %s LIMIT 1", (barcode,))
    if cursor.fetchone() is not None:
        raise CatalogueError("A copy with that barcode already exists.")

    cursor.execute(
        "INSERT INTO copy (title_id, barcode, status, location) "
        "VALUES (%s, %s, %s, %s)",
        (title_id, barcode, status, location),
    )
    return cursor.lastrowid


# 改副本状态：FOR UPDATE 锁行，拒绝 borrowed/reserved。
def update_copy_status(cursor, copy_id, status, location=None):
    if status not in INVENTORY_STATUSES:
        raise CatalogueError("Invalid copy status.")

    cursor.execute(
        "SELECT copy_id, status FROM copy WHERE copy_id = %s FOR UPDATE",
        (copy_id,),
    )
    copy = cursor.fetchone()
    if copy is None:
        raise CatalogueError("That copy does not exist.")
    if copy["status"] not in INVENTORY_STATUSES:
        raise CatalogueError(
            "This copy is currently on loan or reserved and cannot be changed here."
        )

    location = _clean_optional(location) or _default_location(status)
    cursor.execute(
        "UPDATE copy SET status = %s, location = %s WHERE copy_id = %s",
        (status, location, copy_id),
    )
