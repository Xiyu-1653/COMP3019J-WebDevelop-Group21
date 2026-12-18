# 验证账户资料访问权限、密码校验、哈希保存和并发改密冲突处理。
"""Account settings and password changes. No real database writes."""

import unittest
from unittest.mock import MagicMock, patch

from werkzeug.security import check_password_hash, generate_password_hash

from app import create_app
from app.services.account_settings import PasswordError, update_password


PROFILE = {
    "user_id": 2,
    "username": "alice",
    "role": "reader",
    "reader_category": "undergraduate",
    "created_at": "2026-03-01 09:00:00",
}

LIBRARIAN = {
    "user_id": 1,
    "username": "mina",
    "role": "librarian",
    "reader_category": None,
    "created_at": "2026-02-01 09:00:00",
}


def mock_connection():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1
    return connection, cursor


class PasswordServiceTests(unittest.TestCase):
    def setUp(self):
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_rejected_passwords_do_not_touch_the_database(self):  # 无效的密码输入在连接数据库前就被拒绝。
        current = "current-password"
        cases = (
            ("", "updated-password", "updated-password"),
            (current, "short", "short"),
            (current, "x" * 1025, "x" * 1025),
            ("y" * 1025, "updated-password", "updated-password"),
            (current, "updated-password", "different-password"),
            (current, current, current),
        )
        for values in cases:
            with self.subTest(values=values), patch("app.services.account_settings.connect") as connect:
                with self.assertRaises(PasswordError):
                    update_password(2, *values)
                connect.assert_not_called()

    def test_wrong_current_password_does_not_write(self):  # 当前密码错误时不执行更新。
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = {"password_hash": generate_password_hash("current-password")}
        with patch("app.services.account_settings.connect", return_value=connection):
            with self.assertRaises(PasswordError) as caught:
                update_password(2, "wrong-password", "updated-password", "updated-password")
        self.assertIn("incorrect", str(caught.exception))
        self.assertFalse(any("UPDATE" in call.args[0] for call in cursor.execute.call_args_list))
        connection.commit.assert_not_called()

    def test_correct_password_is_stored_as_a_hash_for_that_user_only(self):  # 只更新当前账户，并验证保存的哈希能匹配新密码。
        connection, cursor = mock_connection()
        original = generate_password_hash("current-password")
        cursor.fetchone.return_value = {"password_hash": original}
        updated = "updated-password"
        with patch("app.services.account_settings.connect", return_value=connection):
            update_password(2, "current-password", updated, updated)
        sql, params = cursor.execute.call_args.args
        self.assertIn("UPDATE user", sql)
        self.assertIn("WHERE user_id = %s AND password_hash = %s", sql)
        self.assertNotIn(updated, sql)
        self.assertEqual(params[1], 2)
        self.assertEqual(params[2], original)
        self.assertNotEqual(params[0], updated)
        self.assertTrue(check_password_hash(params[0], updated))
        self.assertFalse(check_password_hash(params[0], "current-password"))
        connection.commit.assert_called_once()

    def test_password_of_8_and_1024_characters_is_accepted(self):  # 新密码长度刚好为 8 或 1024 个字符时都能通过。
        for length in (8, 1024):
            with self.subTest(length=length):
                connection, cursor = mock_connection()
                cursor.fetchone.return_value = {"password_hash": generate_password_hash("current-password")}
                updated = "a" * length
                with patch("app.services.account_settings.connect", return_value=connection):
                    update_password(2, "current-password", updated, updated)
                stored = cursor.execute.call_args.args[1][0]
                self.assertTrue(check_password_hash(stored, updated))

    def test_lost_password_race_does_not_commit(self):  # 旧哈希已变化时不提交本次修改。
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = {"password_hash": generate_password_hash("current-password")}
        cursor.rowcount = 0
        with patch("app.services.account_settings.connect", return_value=connection):
            with self.assertRaises(PasswordError) as caught:
                update_password(2, "current-password", "updated-password", "updated-password")
        self.assertEqual(caught.exception.status, 409)
        self.assertNotIn("current-password", str(caught.exception))
        connection.commit.assert_not_called()
        connection.rollback.assert_called()


class AccountSettingsRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="test-only")
        self.app.logger.disabled = True
        self.addCleanup(setattr, self.app.logger, "disabled", False)
        self.client = self.app.test_client()
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)

    def sign_in(self, role="reader", user_id=2):
        with self.client.session_transaction() as session:
            session.clear()
            session.update(
                user_id=user_id,
                username="alice" if role == "reader" else "mina",
                role=role,
                reader_category="undergraduate" if role == "reader" else None,
                _account_csrf="test-csrf",
            )

    def password_form(self, **overrides):
        data = {
            "csrf_token": "test-csrf",
            "user_id": "999",
            "current_password": "current-password",
            "new_password": "updated-password",
            "confirm_password": "updated-password",
        }
        data.update(overrides)
        return data

    def test_reader_and_librarian_can_view_their_own_settings(self):  # 读者和馆员都能查看各自的设置。
        self.sign_in()
        with patch("app.blueprints.account.load_account", return_value=PROFILE) as load:
            reader = self.client.get("/my/settings?user_id=999")
        load.assert_called_once_with(2)
        self.assertEqual(reader.status_code, 200)
        self.assertIn(b"alice", reader.data)
        self.assertIn(b"Undergraduate", reader.data)
        self.assertIn(b"Reader category", reader.data)
        self.assertIn(b"2026-03-01 09:00:00", reader.data)
        self.assertIn(b"/my/settings/password", reader.data)
        self.assertNotIn(b"Email", reader.data)
        self.assertNotIn(b"Phone", reader.data)
        self.assertEqual(reader.headers["Cache-Control"], "no-store")

        self.sign_in("librarian", 1)
        with patch("app.blueprints.account.load_account", return_value=LIBRARIAN) as load:
            librarian = self.client.get("/my/settings?user_id=2")
        load.assert_called_once_with(1)
        self.assertEqual(librarian.status_code, 200)
        self.assertIn(b"mina", librarian.data)
        self.assertIn(b"Librarian", librarian.data)
        self.assertNotIn(b"Reader category", librarian.data)

    def test_anonymous_visitors_cannot_view_or_change_settings(self):  # 未登录用户不能查看资料或修改密码。
        with patch("app.blueprints.account.load_account") as load, \
             patch("app.blueprints.account.update_password") as update:
            viewing = self.client.get("/my/settings")
            changing = self.client.post("/my/settings/password", data=self.password_form())
        self.assertIn("/login", viewing.location)
        self.assertIn("/login", changing.location)
        load.assert_not_called()
        update.assert_not_called()

    def test_correct_password_updates_only_the_session_user_and_keeps_the_login(self):  # 忽略表单中的其他用户编号，改密成功后保持登录。
        self.sign_in()
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = {"password_hash": generate_password_hash("current-password")}
        with patch("app.services.account_settings.connect", return_value=connection):
            response = self.client.post("/my/settings/password", data=self.password_form())
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.endswith("/my/settings"))
        sql, params = cursor.execute.call_args.args
        self.assertIn("WHERE user_id = %s AND password_hash = %s", sql)
        self.assertEqual(params[1], 2)
        self.assertNotEqual(params[0], "updated-password")
        self.assertTrue(check_password_hash(params[0], "updated-password"))
        self.assertNotIn(b"updated-password", response.data)
        with self.client.session_transaction() as session:
            self.assertEqual(session["user_id"], 2)
            self.assertIn("Password updated.", [text for _, text in session["_flashes"]])

    def test_password_changed_elsewhere_returns_409_and_does_not_commit(self):  # 其他会话已改密时返回 409，不覆盖新密码。
        self.sign_in()
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = {"password_hash": generate_password_hash("current-password")}
        cursor.rowcount = 0
        with patch("app.services.account_settings.connect", return_value=connection):
            response = self.client.post(
                "/my/settings/password",
                data=self.password_form(),
                headers={"Accept": "application/json"},
            )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json["ok"])
        self.assertNotIn("current-password", response.get_data(as_text=True))
        connection.commit.assert_not_called()

    def test_wrong_current_password_is_rejected(self):  # 当前密码不正确时拒绝修改。
        self.sign_in()
        stored = generate_password_hash("current-password")
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = {"password_hash": stored}
        with patch("app.services.account_settings.connect", return_value=connection), \
             patch("app.blueprints.account.load_account", return_value=PROFILE):
            response = self.client.post(
                "/my/settings/password",
                data=self.password_form(current_password="wrong-password"),
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Current password is incorrect.", response.data)
        self.assertNotIn(b"wrong-password", response.data)
        self.assertNotIn(stored.encode(), response.data)
        self.assertFalse(any("UPDATE" in call.args[0] for call in cursor.execute.call_args_list))

    def test_mismatched_and_short_passwords_are_rejected(self):  # 两次输入不一致或新密码太短时拒绝修改。
        self.sign_in()
        cases = (
            {"new_password": "updated-password", "confirm_password": "other-password"},
            {"new_password": "short", "confirm_password": "short"},
            {"new_password": "", "confirm_password": ""},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides), \
                 patch("app.services.account_settings.connect") as connect, \
                 patch("app.blueprints.account.load_account", return_value=PROFILE):
                response = self.client.post("/my/settings/password", data=self.password_form(**overrides))
            self.assertEqual(response.status_code, 400)
            connect.assert_not_called()
            self.assertNotIn(b"Password updated.", response.data)

    def test_csrf_failure_does_not_update_the_password(self):  # 令牌校验失败时不更新密码。
        self.sign_in()
        for token in ("", "wrong"):
            with self.subTest(token=token), patch("app.blueprints.account.update_password") as update:
                response = self.client.post(
                    "/my/settings/password",
                    data=self.password_form(csrf_token=token),
                    headers={"Accept": "application/json"},
                )
            self.assertEqual(response.status_code, 400)
            self.assertFalse(response.json["ok"])
            update.assert_not_called()

    def test_database_error_does_not_leak_internal_details(self):  # 数据库异常时不向用户暴露内部错误。
        self.sign_in()
        with patch("app.blueprints.account.update_password", side_effect=RuntimeError("PRIVATE_DB_HOST")), \
             patch("app.blueprints.account.load_account", return_value=PROFILE):
            response = self.client.post("/my/settings/password", data=self.password_form())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"PRIVATE_DB_HOST", response.data)
        self.assertNotIn(b"Traceback", response.data)
        self.assertIn(b"Could not update your password", response.data)

    def test_settings_read_failure_is_not_an_empty_profile(self):  # 资料读取失败时显示错误，避免误显示为空账户。
        self.sign_in()
        with patch("app.blueprints.account.load_account", side_effect=RuntimeError("PRIVATE_DB_HOST")):
            response = self.client.get("/my/settings")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"PRIVATE_DB_HOST", response.data)
        self.assertIn(b"temporarily unavailable", response.data)
        self.assertNotIn(b"Update password", response.data)
