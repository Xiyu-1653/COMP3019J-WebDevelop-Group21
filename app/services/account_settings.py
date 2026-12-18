# 查询个人资料并验证改密请求，更新时核对旧密码哈希以防并发覆盖。
"""Account details and password changes for the signed-in user.

Only columns that already exist on ``user`` are read. The password is stored
with Werkzeug's hash and the plaintext is never written to the database.
"""

from werkzeug.security import check_password_hash, generate_password_hash

from app.db import connect

PASSWORD_MIN = 8
PASSWORD_MAX = 1024


# 把改密失败原因和对应的 HTTP 状态码一起交给路由。
class PasswordError(ValueError):
    """A password change the user can correct."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# 设置页只读取展示所需的账户资料，不返回密码哈希。
def load_account(user_id):
    """Return the public profile for one account, or None if it does not exist."""
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT user_id, username, role, reader_category, created_at,
                   COALESCE(graduation_date, CASE reader_category
                       WHEN 'undergraduate' THEN DATE_ADD(DATE(created_at), INTERVAL 4 YEAR)
                       WHEN 'postgraduate' THEN DATE_ADD(DATE(created_at), INTERVAL 3 YEAR)
                   END) AS expected_graduation
            FROM user
            WHERE user_id = %s
            """,
            (user_id,),
        )
        return cursor.fetchone()


# 先检查密码长度、两次输入是否一致以及新旧密码是否相同，避免无效请求访问数据库。
def _validate_new_password(current_password, new_password, confirm_password):
    if (
        not isinstance(current_password, str)
        or not isinstance(new_password, str)
        or not isinstance(confirm_password, str)
        or not current_password
        or not new_password
        or not confirm_password
    ):
        raise PasswordError("Enter your current password, a new password, and the confirmation.")
    if len(current_password) > PASSWORD_MAX:
        raise PasswordError("Current password is too long.")
    if len(new_password) < PASSWORD_MIN or len(new_password) > PASSWORD_MAX:
        raise PasswordError("New password must be 8 to 1024 characters.")
    if new_password != confirm_password:
        raise PasswordError("New password and confirmation do not match.")
    if new_password == current_password:
        raise PasswordError("Choose a new password that is different from your current password.")


# 更新时同时匹配用户编号和旧哈希，防止两个会话用同一个旧密码先后覆盖修改。
def update_password(user_id, current_password, new_password, confirm_password):
    """Replace this account's password after the current one checks out.

    The stored value is a hash. The update matches the hash that was just
    checked, so two requests using the same old password cannot both commit:
    the second finds that the stored hash has already changed. Other accounts
    are never updated.
    """
    _validate_new_password(current_password, new_password, confirm_password)
    with connect() as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT password_hash FROM user WHERE user_id = %s",
                    (user_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise PasswordError("Account not found.", 404)
                original_hash = row["password_hash"]
                if not check_password_hash(original_hash, current_password):
                    raise PasswordError("Current password is incorrect.")
                # Hash outside the update. The WHERE clause is the concurrency guard.
                cursor.execute(
                    """
                    UPDATE user
                    SET password_hash = %s
                    WHERE user_id = %s AND password_hash = %s
                    """,
                    (generate_password_hash(new_password), user_id, original_hash),
                )
                if cursor.rowcount != 1:
                    raise PasswordError(
                        "Your password was changed in another session. "
                        "Enter the latest password and try again.",
                        409,
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
