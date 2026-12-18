# 验证登录跳转、会话超时、CSRF 校验和读者主页的数据访问范围。
"""Account entry regressions; no real database connections."""

import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from app import create_app
from app.services.account_summary import load_reader_dashboard
from app.blueprints.auth import _safe_next


def dashboard_data():
    return {
        "summary": {"on_loan": 2, "due_soon": 1, "overdue": 1, "ready": 1,
                    "waiting": 2, "unpaid_count": 1, "unpaid_amount": 5},
        "loans": [{"loan_id": 1, "title_id": 1, "title": "My borrowed book",
                   "overdue": True, "due_at": "2026-11-29 12:00"}],
        "ready": [{"reservation_id": 1, "title_id": 2, "title": "My reserved book",
                   "collect_deadline": "2026-12-02 12:00"}],
    }


class AccountEntryTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="test-only")
        self.app.logger.disabled = True
        self.addCleanup(setattr, self.app.logger, "disabled", False)
        self.client = self.app.test_client()
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)

    def sign_in(self, role="reader"):
        with self.client.session_transaction() as session:
            session.update(user_id=2, username="alice", role=role, reader_category="undergraduate")

    def post_login(self, data):
        with self.client.session_transaction() as session:
            session["_account_csrf"] = "test-csrf"
        payload = {"csrf_token": "test-csrf"}
        payload.update(data)
        return self.client.post("/login", data=payload)

    def test_session_is_sixty_minutes_and_expires_when_inactive(self):  # 验证会话有效期为 60 分钟，超时后需要重新登录。
        self.assertEqual(self.app.config["PERMANENT_SESSION_LIFETIME"], timedelta(minutes=60))
        self.assertTrue(self.app.config["SESSION_REFRESH_EACH_REQUEST"])
        serializer = self.app.session_interface.get_signing_serializer(self.app)
        with patch("itsdangerous.timed.time.time", return_value=100000):
            cookie = serializer.dumps({"user_id": 2, "role": "reader", "_permanent": True})
        self.client.set_cookie("session", cookie)
        with patch("itsdangerous.timed.time.time", return_value=103601):
            response = self.client.get("/my")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.location)

    def test_login_preserves_search_and_filters(self):  # 登录后返回原搜索页，保留关键词和筛选条件。
        target = "/catalogue?q=Algorithms&category=Computing&page=2"
        response = self.client.get(target)
        query = parse_qs(urlsplit(response.location).query)
        self.assertEqual(query["next"], [target])
        user = {"user_id": 2, "username": "alice", "password_hash": "mock",
                "role": "reader", "reader_category": "undergraduate"}
        with patch("app.blueprints.auth._find_user", return_value=user), patch(
            "app.blueprints.auth.check_password_hash", return_value=True
        ):
            response = self.post_login({"username": "alice", "password": "pass", "next": query["next"][0]})
        self.assertEqual(response.location, target)

    def test_encoded_external_redirects_are_rejected(self):  # 对外部地址进行编码也不能绕过跳转检查。
        for value in ["//evil.test", "/\\evil.test", "/%5cevil.test", "/%2fevil.test",
                      "/%252fevil.test", "/\nevil.test", "/%0devil.test"]:
            with self.subTest(value=value):
                self.assertIsNone(_safe_next(value))
        self.assertEqual(_safe_next("/catalogue?q=Clean%20Code"), "/catalogue?q=Clean%20Code")

    def test_expired_write_returns_to_account_instead_of_replaying_post_url(self):  # 写操作过期后返回账户页，避免用 GET 重新访问提交地址。
        with patch("app.blueprints.account.load_renew_loan") as renew:
            response = self.client.post("/loans/10/renew")
        renew.assert_not_called()
        self.assertEqual(parse_qs(urlsplit(response.location).query)["next"], ["/my"])

    def test_invalid_form_does_not_query_database(self):  # 登录信息不合要求时不查数据库。
        for data in [{}, {"username": "  ", "password": "x"},
                     {"username": "alice", "password": ""},
                     {"username": "x" * 51, "password": "x"},
                     {"username": "alice", "password": "x" * 1025}]:
            with self.subTest(data_length=len(str(data))), patch("app.blueprints.auth._find_user") as find:
                self.assertEqual(self.post_login(data).status_code, 400)
                find.assert_not_called()

    def test_login_database_failure_does_not_expose_details(self):  # 登录查询失败时不向用户显示数据库错误详情。
        with patch("app.blueprints.auth._find_user", side_effect=RuntimeError("PRIVATE_DB_HOST")):
            response = self.post_login({"username": "alice", "password": "pass"})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"PRIVATE_DB_HOST", response.data)

    def test_dashboard_uses_only_session_identity(self):  # 在网址中指定其他用户编号也只能查看自己的主页。
        self.sign_in()
        with patch("app.blueprints.account.load_reader_dashboard", return_value=dashboard_data()) as load:
            response = self.client.get("/my?reader_id=999")
        load.assert_called_once_with(2)
        self.assertEqual(response.status_code, 200)
        for text in [b"My Library", b"My borrowed book", b"My reserved book", b"5.00",
                     b"Self-service", b"My Reviews", b"Account Settings"]:
            self.assertIn(text, response.data)

    def test_graduation_reminder_window(self):  # 检查毕业提醒在规定时间范围内才出现。
        self.sign_in()
        for days in (None, 31, 30, 14, -1):
            data = dashboard_data()
            data["summary"].update(graduation_days=days, graduation_date="2027-06-30")
            with patch("app.blueprints.account.load_reader_dashboard", return_value=data):
                page = self.client.get("/my").data
            self.assertEqual(b"Graduation date:" in page, days in (30, 14, -1))
            self.assertEqual(b"renewal are closed" in page, days in (14, -1))

    def test_dashboard_failure_is_distinct_from_empty_account(self):  # 区分主页加载失败和账户暂无记录。
        self.sign_in()
        with patch("app.blueprints.account.load_reader_dashboard", side_effect=RuntimeError("PRIVATE_DB_HOST")):
            response = self.client.get("/my")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"PRIVATE_DB_HOST", response.data)
        self.assertNotIn(b"You have no books", response.data)
        self.assertIn(b"temporarily unavailable", response.data)

    def test_dashboard_blocks_anonymous_and_librarian_before_loading(self):  # 未登录用户和馆员都不能触发读者主页查询。
        with patch("app.blueprints.account.load_reader_dashboard") as load:
            self.assertIn("/login", self.client.get("/my").location)
            self.sign_in("librarian")
            self.assertTrue(self.client.get("/my").location.endswith("/desk"))
        load.assert_not_called()

    def test_dashboard_queries_are_read_only_and_reader_scoped(self):  # 主页查询只读，并按当前读者编号限制结果。
        connection = MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [
            {"on_loan": 0, "due_soon": 0, "overdue": 0},
            {"waiting": 0, "ready": 0}, {"unpaid_count": 0, "unpaid_amount": 0},
        ]
        cursor.fetchall.side_effect = [[], []]
        with patch("app.services.account_summary.connect", return_value=connection):
            data = load_reader_dashboard(42)
        for call in cursor.execute.call_args_list:
            sql, params = call.args
            self.assertEqual(params, (42,))
            self.assertTrue(sql.strip().startswith("SELECT"))
            self.assertRegex(sql, r"(reader_id|u\.user_id) = %s")
        self.assertEqual(data["summary"]["ready"], 0)
        self.assertEqual(data["loans"], [])
        connection.commit.assert_not_called()

    def test_login_form_includes_csrf_token(self):  # 登录表单包含当前会话的防伪令牌。
        response = self.client.get("/login")
        self.assertIn(b'name="csrf_token"', response.data)

    def test_login_without_csrf_does_not_query_or_sign_in(self):  # 缺少令牌时不查询用户，也不建立登录会话。
        with patch("app.blueprints.auth._find_user") as find:
            response = self.client.post("/login", data={"username": "alice", "password": "secret-pass"})
        self.assertEqual(response.status_code, 400)
        find.assert_not_called()
        body = response.get_data(as_text=True)
        self.assertIn("This page has expired", body)
        self.assertNotIn("secret-pass", body)
        with self.client.session_transaction() as session:
            self.assertNotIn("user_id", session)

    def test_logout_without_csrf_keeps_the_session(self):  # 缺少令牌的退出请求不能清除登录状态。
        self.sign_in()
        response = self.client.post("/logout")
        self.assertEqual(response.status_code, 400)
        with self.client.session_transaction() as session:
            self.assertEqual(session["user_id"], 2)

    def test_account_uses_circulation_renewal_service(self):
        from app.blueprints import account
        from app.services import circulation_renewal as renewal
        self.assertIs(account.load_renew_loan, renewal.load_renew_loan)
        self.assertIs(account.get_reader_loans, renewal.get_reader_loans)
