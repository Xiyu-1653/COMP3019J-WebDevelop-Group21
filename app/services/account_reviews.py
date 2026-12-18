# 校验评分和评论，按作者权限增删改查书评并统计每本书的平均分。
"""Reader book reviews stored in the existing review table.

The caller supplies the signed-in user id. This module never reads an id from
the request, and it does not change loans, reservations or fees.
"""

from pymysql.err import IntegrityError

from app.db import connect

COMMENT_LIMIT = 1000
INVALID_RATING = "Choose a rating from 1 to 5."
COMMENT_TOO_LONG = "Comments can be at most 1000 characters."
DUPLICATE_REVIEW = "You have already reviewed this book. Edit your existing review instead."
MISSING_TITLE = "That book does not exist."

_ONE_REVIEW_SQL = """
    SELECT r.review_id, r.user_id, r.title_id, r.rating, r.comment,
           r.created_at, r.updated_at, u.username, t.title
    FROM review AS r
    JOIN user AS u ON u.user_id = r.user_id
    JOIN title AS t ON t.title_id = r.title_id
    WHERE r.review_id = %s
"""

_TITLE_REVIEWS_SQL = """
    SELECT r.review_id, r.user_id, r.title_id, r.rating, r.comment,
           r.created_at, r.updated_at, u.username, t.title
    FROM review AS r
    JOIN user AS u ON u.user_id = r.user_id
    JOIN title AS t ON t.title_id = r.title_id
    WHERE r.title_id = %s
    ORDER BY r.created_at DESC, r.review_id DESC
"""


# 将书评校验错误和对应的 HTTP 状态码一起传给路由。
class ReviewError(ValueError):
    """A review the reader can correct, or a book that is not there."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# 评分只接受 1 到 5 的整数，排除会被当成整数的布尔值。
def _clean_rating(rating):
    if isinstance(rating, bool):
        raise ReviewError(INVALID_RATING)
    try:
        value = int(str(rating).strip())
    except (TypeError, ValueError):
        raise ReviewError(INVALID_RATING) from None
    if value < 1 or value > 5:
        raise ReviewError(INVALID_RATING)
    return value


# 去掉首尾空白，空评论存为 NULL，正文最多保留 1000 个字符。
def _clean_comment(comment):
    if comment is None:
        return None
    text = str(comment).strip()
    if not text:
        return None
    if len(text) > COMMENT_LIMIT:
        raise ReviewError(COMMENT_TOO_LONG)
    return text


# 没有评分时保留空值，整数平均分省略小数部分。
def _rounded_average(value):
    if value is None:
        return None
    rounded = round(float(value), 1)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


# 只返回页面需要的字段，用 mine 表示归属，避免公开用户编号。
def _public_review(row):
    """Fields a page may show. The account password and raw user id stay out."""
    return {
        "review_id": int(row["review_id"]),
        "title_id": int(row["title_id"]),
        "username": row.get("username") or "",
        "title": row.get("title") or "",
        "rating": int(row["rating"]),
        "comment": row["comment"] or "",
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "mine": bool(row.get("mine")),
    }


# 将重复书评、书目不存在和评分越界等数据库错误转换为用户提示。
def _integrity_message(exc):
    code = exc.args[0] if exc.args else None
    if code == 1062:
        return DUPLICATE_REVIEW, 409
    if code == 1452:
        return MISSING_TITLE, 404
    if code == 3819:
        return INVALID_RATING, 400
    return None


# 写入成功后统一提交，出错时回滚，防止页面误报保存成功。
def _commit(operation):
    """Run one write. A failed write is rolled back and not reported as saved."""
    with connect() as connection:
        try:
            with connection.cursor() as cursor:
                result = operation(cursor)
            connection.commit()
            return result
        except IntegrityError as exc:
            connection.rollback()
            message = _integrity_message(exc)
            if message is not None:
                text, status = message
                raise ReviewError(text, status) from exc
            raise
        except Exception:
            connection.rollback()
            raise


# 只读查询共用连接和游标的管理逻辑。
def _read(operation):
    with connect() as connection, connection.cursor() as cursor:
        return operation(cursor)


# 按书目统计书评数和平均分，供页面在增删改后刷新。
def _summary(cursor, title_id):
    cursor.execute(
        """
        SELECT COUNT(*) AS review_count, AVG(rating) AS average_rating
        FROM review
        WHERE title_id = %s
        """,
        (title_id,),
    )
    row = cursor.fetchone()
    count = int(row["review_count"] or 0)
    average = None if count == 0 else _rounded_average(row["average_rating"])
    return {"review_count": count, "average_rating": average}


# 重新读取写入后的书评，并根据当前用户判断归属。
def _load_review(cursor, review_id, viewer_id):
    cursor.execute(_ONE_REVIEW_SQL, (review_id,))
    row = cursor.fetchone()
    if row is None:
        raise LookupError("Review not found")
    owned = dict(row)
    owned["mine"] = owned["user_id"] == viewer_id
    return _public_review(owned)


# 区分书目不存在和暂无书评，同时判断当前用户是否已评价。
def load_title_reviews(title_id, viewer_id):
    """Return one book's public reviews, or None when the title does not exist."""

    def operation(cursor):
        cursor.execute(
            "SELECT title_id, title, author FROM title WHERE title_id = %s",
            (title_id,),
        )
        title = cursor.fetchone()
        if title is None:
            return None
        cursor.execute(_TITLE_REVIEWS_SQL, (title_id,))
        reviews = []
        for row in cursor.fetchall():
            item = dict(row)
            item["mine"] = viewer_id is not None and item["user_id"] == viewer_id
            reviews.append(_public_review(item))
        return {
            "title": {
                "title_id": title["title_id"],
                "title": title["title"],
                "author": title["author"],
            },
            "reviews": reviews,
            "review_count": len(reviews),
            "average_rating": _rounded_average(
                None if not reviews else sum(item["rating"] for item in reviews) / len(reviews)
            ),
        }

    return _read(operation)


# 只查询本人写过的书评，最近有改动的排在前面。
def load_my_reviews(user_id):
    """Return reviews written by this user, newest activity first."""

    def operation(cursor):
        cursor.execute(
            """
            SELECT r.review_id, r.user_id, r.title_id, r.rating, r.comment,
                   r.created_at, r.updated_at, t.title
            FROM review AS r
            JOIN title AS t ON t.title_id = r.title_id
            WHERE r.user_id = %s
            ORDER BY r.updated_at DESC, r.review_id DESC
            """,
            (user_id,),
        )
        reviews = []
        for row in cursor.fetchall():
            item = dict(row)
            item["mine"] = True
            item["username"] = ""
            reviews.append(_public_review(item))
        return reviews

    return _read(operation)


# 先检查是否已评价，并发提交时由数据库唯一约束拦截重复书评。
def create_review(user_id, title_id, rating, comment):
    """Insert one review. The unique key rejects a concurrent second insert."""
    rating_value = _clean_rating(rating)
    comment_value = _clean_comment(comment)

    def operation(cursor):
        cursor.execute("SELECT title_id FROM title WHERE title_id = %s", (title_id,))
        if cursor.fetchone() is None:
            raise ReviewError(MISSING_TITLE, 404)
        cursor.execute(
            "SELECT review_id FROM review WHERE user_id = %s AND title_id = %s",
            (user_id, title_id),
        )
        if cursor.fetchone() is not None:
            raise ReviewError(DUPLICATE_REVIEW, 409)
        cursor.execute(
            """
            INSERT INTO review (user_id, title_id, rating, comment)
            VALUES (%s, %s, %s, %s)
            """,
            (user_id, title_id, rating_value, comment_value),
        )
        review = _load_review(cursor, cursor.lastrowid, user_id)
        return {"review": review, "title_id": title_id, **_summary(cursor, title_id)}

    return _commit(operation)


# 先确认书评归属，更新时再次匹配作者编号，避免修改他人的书评。
def update_review(user_id, review_id, rating, comment):
    """Update a review only when both the id and the owner match.

    Concurrent edits use last-write-wins. Rating and comment are written in
    one statement, so a saved review never mixes fields from two requests.
    """
    rating_value = _clean_rating(rating)
    comment_value = _clean_comment(comment)

    def operation(cursor):
        cursor.execute(
            "SELECT title_id FROM review WHERE review_id = %s AND user_id = %s",
            (review_id, user_id),
        )
        owned = cursor.fetchone()
        if owned is None:
            raise LookupError("Review not found")
        # MySQL reports rowcount 0 when the values do not change, so ownership
        # comes from the SELECT above rather than from the update count.
        cursor.execute(
            """
            UPDATE review
            SET rating = %s, comment = %s
            WHERE review_id = %s AND user_id = %s
            """,
            (rating_value, comment_value, review_id, user_id),
        )
        review = _load_review(cursor, review_id, user_id)
        return {"review": review, "title_id": owned["title_id"], **_summary(cursor, owned["title_id"])}

    return _commit(operation)


# 删除时同时匹配书评和作者编号，确认实际删除一条后再统计评分。
def delete_review(user_id, review_id):
    """Delete a review only when both the id and the owner match."""

    def operation(cursor):
        cursor.execute(
            "SELECT title_id FROM review WHERE review_id = %s AND user_id = %s",
            (review_id, user_id),
        )
        owned = cursor.fetchone()
        if owned is None:
            raise LookupError("Review not found")
        cursor.execute(
            "DELETE FROM review WHERE review_id = %s AND user_id = %s",
            (review_id, user_id),
        )
        if cursor.rowcount != 1:
            raise LookupError("Review not found")
        return {"review_id": review_id, "title_id": owned["title_id"], **_summary(cursor, owned["title_id"])}

    return _commit(operation)
