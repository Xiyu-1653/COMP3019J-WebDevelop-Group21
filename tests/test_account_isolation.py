# 模拟多个浏览器和标签页，验证登录状态、账户数据和 CSRF 令牌的隔离范围。
"""Separate browser sessions do not share identity. No real database connections."""

import unittest
from datetime import timedelta
from unittest.mock import patch

from app import create_app


def dashboard(title):
    return {
        "summary": {
            "on_loan": 0, "due_soon": 0, "overdue": 0, "ready": 0,
            "waiting": 0, "unpaid_count": 0, "unpaid_amount": 0,
        },
        "loans": [],
        "ready": [],
        "label": title,
    }


class SessionIsolationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="isolation-test")
        self.app.logger.disabled = True
        self.addCleanup(setattr, self.app.logger, "disabled", False)
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)
        # Two clients are two browsers. One client is one browser, including its tabs.
        self.alice = self.app.test_client()
        self.bob = self.app.test_client()

    def sign_in(self, client, user_id, username, role="reader", token="csrf"):
        with client.session_transaction() as session:
            session.clear()
            session.update(
                user_id=user_id,
                username=username,
                role=role,
                reader_category="undergraduate" if role == "reader" else None,
                _account_csrf=token,
            )

    def test_two_browsers_keep_separate_sessions_and_data(self):  # 两个浏览器分别登录后，各自只能看到自己的账户数据。
        self.sign_in(self.alice, 2, "alice", token="alice-token")
        self.sign_in(self.bob, 3, "bob", token="bob-token")
        seen = []

        def load(user_id):
            seen.append(user_id)
            title = "Alice book" if user_id == 2 else "Bob book"
            data = dashboard(title)
            data["loans"] = [{
                "loan_id": user_id, "title_id": user_id, "title": title,
                "overdue": False, "due_soon": False, "due_at": "2026-12-20",
            }]
            return data

        with patch("app.blueprints.account.load_reader_dashboard", side_effect=load):
            alice_page = self.alice.get("/my?user_id=3")
            bob_page = self.bob.get("/my?user_id=2")
        self.assertEqual(seen, [2, 3])
        self.assertIn(b"Alice book", alice_page.data)
        self.assertNotIn(b"Bob book", alice_page.data)
        self.assertIn(b"Bob book", bob_page.data)
        self.assertNotIn(b"Alice book", bob_page.data)
        with self.alice.session_transaction() as session:
            self.assertEqual(session["user_id"], 2)
        with self.bob.session_transaction() as session:
            self.assertEqual(session["user_id"], 3)

    def test_tabs_in_one_browser_share_one_session(self):  # 同一浏览器的多个标签页共用登录身份。
        self.sign_in(self.alice, 2, "alice")
        with patch("app.blueprints.account.load_reader_dashboard", return_value=dashboard("Alice")) as load:
            first = self.alice.get("/my")
            second = self.alice.get("/my")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(load.call_args_list[0].args, (2,))
        self.assertEqual(load.call_args_list[1].args, (2,))

    def test_logout_in_one_browser_leaves_the_other_signed_in(self):  # 在一个浏览器退出，另一个浏览器仍保持登录。
        self.sign_in(self.alice, 2, "alice", token="alice-token")
        self.sign_in(self.bob, 3, "bob", token="bob-token")
        response = self.alice.post("/logout", data={"csrf_token": "alice-token"})
        self.assertEqual(response.status_code, 303)
        with self.alice.session_transaction() as session:
            self.assertNotIn("user_id", session)
        with self.bob.session_transaction() as session:
            self.assertEqual(session["user_id"], 3)
        with patch("app.blueprints.account.load_reader_dashboard", return_value=dashboard("Bob")) as load:
            self.assertEqual(self.bob.get("/my").status_code, 200)
        load.assert_called_once_with(3)
        self.assertEqual(self.alice.get("/my").status_code, 302)

    def test_one_sessions_csrf_token_does_not_authorize_the_other(self):  # 另一个会话的令牌不能通过当前请求的校验。
        self.sign_in(self.alice, 2, "alice", token="alice-token")
        self.sign_in(self.bob, 3, "bob", token="bob-token")
        with patch("app.blueprints.account.load_renew_loan") as renew:
            response = self.bob.post(
                "/loans/4/renew",
                data={"csrf_token": "alice-token"},
                headers={"Accept": "application/json"},
            )
        self.assertEqual(response.status_code, 400)
        renew.assert_not_called()

    def test_reader_session_cannot_gain_librarian_access(self):  # 读者即使直接访问馆员页面也无法获得权限。
        self.sign_in(self.alice, 2, "alice")
        with patch("app.blueprints.catalogue.load_catalogue") as load:
            response = self.alice.get("/inventory")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/catalogue"))
        load.assert_not_called()
        with self.alice.session_transaction() as session:
            self.assertEqual(session["role"], "reader")

    def test_expired_session_rejects_a_protected_write(self):  # 会话过期后拒绝写入，避免继续使用旧身份。
        self.assertEqual(self.app.config["PERMANENT_SESSION_LIFETIME"], timedelta(minutes=60))
        serializer = self.app.session_interface.get_signing_serializer(self.app)
        with patch("itsdangerous.timed.time.time", return_value=1_000_000):
            cookie = serializer.dumps({
                "user_id": 2, "role": "reader", "reader_category": "undergraduate",
                "_permanent": True, "_account_csrf": "token",
            })
        self.alice.set_cookie("session", cookie)
        with patch("itsdangerous.timed.time.time", return_value=1_003_601), \
             patch("app.blueprints.account.load_renew_loan") as renew:
            response = self.alice.post("/loans/10/renew", data={"csrf_token": "token"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.location)
        self.assertIn("next=/my", response.location)
        renew.assert_not_called()

    def test_signing_in_again_does_not_replay_the_rejected_post(self):  # 重新登录后不会再次提交之前被拒绝的表单。
        with patch("app.blueprints.account.load_renew_loan") as renew:
            denied = self.alice.post("/loans/10/renew")
        renew.assert_not_called()
        self.assertIn("next=/my", denied.location)
        user = {
            "user_id": 2, "username": "alice", "password_hash": "mock",
            "role": "reader", "reader_category": "undergraduate",
        }
        with self.alice.session_transaction() as session:
            session["_account_csrf"] = "login-token"
        with patch("app.blueprints.auth._find_user", return_value=user), \
             patch("app.blueprints.auth.check_password_hash", return_value=True), \
             patch("app.blueprints.account.load_renew_loan") as renew:
            signed_in = self.alice.post("/login", data={
                "username": "alice", "password": "pass",
                "csrf_token": "login-token", "next": "/my",
            })
        self.assertEqual(signed_in.status_code, 303)
        self.assertTrue(signed_in.location.endswith("/my"))
        renew.assert_not_called()
