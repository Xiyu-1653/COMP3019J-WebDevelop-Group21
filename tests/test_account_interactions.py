# 验证通知和续借接口的异步响应、权限检查及异常处理。
"""Reader account actions, ownership and failure feedback, without MySQL writes."""

import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import create_app
from app.services import account_notices
from app.blueprints import account


def notice(status="expired", **changes):
    row = {"notification_id": 7, "reservation_id": 11, "title_id": 3,
           "title": "A reserved book", "message": "Your reserved copy is ready for collection.",
           "created_at": "2026-11-20 10:00:00", "is_read": 0,
           "current_status": status, "collect_deadline": "2026-11-23 10:00:00"}
    row.update(changes)
    return row


class AccountInteractionTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="test-only")
        self.client = self.app.test_client()
        self.app.logger.disabled = True
        self.addCleanup(setattr, self.app.logger, "disabled", False)
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)
        self.sign_in()

    def sign_in(self, role="reader"):
        with self.client.session_transaction() as session:
            session.update(user_id=2, username="alice", role=role,
                           reader_category="undergraduate", _account_csrf="test-token")

    def post(self, path, **kwargs):
        return self.client.post(path, data={"csrf_token": "test-token", "reader_id": "999"},
                                headers={"Accept": "application/json"}, **kwargs)

    def test_notice_list_displays_current_state_instead_of_only_old_message(self):
        for status, expected in [("expired", "no longer available"), ("ready", "Collect by"),
                                 ("cancelled", "Cancelled"), ("fulfilled", "Collected")]:
            data = {"rows": [notice(status)], "unread": 1, "page": 1, "pages": 1}
            with self.subTest(status=status), patch.object(account_notices, "load_notices", return_value=data) as load:
                response = self.client.get("/my/notices?reader_id=999")
            load.assert_called_once_with(2, 1)
            self.assertEqual(response.status_code, 200)
            self.assertIn(expected, response.get_data(as_text=True))
            self.assertIn("/my/notices/7/reservation", response.get_data(as_text=True))

    def test_notice_content_is_escaped(self):
        data = {"rows": [notice(message="<script>alert(1)</script>")], "unread": 1, "page": 1, "pages": 1}
        with patch.object(account_notices, "load_notices", return_value=data):
            response = self.client.get("/my/notices")
        self.assertNotIn(b"<script>alert(1)</script>", response.data)
        self.assertIn(b"&lt;script&gt;", response.data)

    def test_notice_link_reloads_owned_reservation(self):
        with patch.object(account_notices, "notice_reservation", return_value=notice()) as load:
            response = self.client.get("/my/notices/7/reservation?reader_id=999")
        load.assert_called_once_with(2, 7)
        self.assertIn(b"Current status: Expired", response.data)
        with patch.object(account_notices, "notice_reservation", return_value=None):
            self.assertEqual(self.client.get("/my/notices/7/reservation").status_code, 404)

    def test_unread_count_uses_session_and_disables_caching(self):
        with patch.object(account_notices, "unread_count", return_value=3) as load:
            response = self.client.get("/my/notices/count?reader_id=999")
        load.assert_called_once_with(2)
        self.assertEqual(response.json, {"unread": 3})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_mark_one_and_all_ignore_submitted_identity(self):
        with patch.object(account_notices, "mark_read") as mark:
            response = self.post("/notices/7/read")
            self.assertTrue(response.json["ok"])
            mark.assert_called_once_with(2, 7)
        with patch.object(account_notices, "mark_read") as mark:
            self.assertTrue(self.post("/my/notices/read-all").json["ok"])
            mark.assert_called_once_with(2, None)

    def test_foreign_notice_does_not_report_success(self):
        with patch.object(account_notices, "mark_read", side_effect=LookupError):
            response = self.post("/notices/999/read")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json["ok"])

    def test_notice_actions_have_working_non_javascript_fallback(self):
        with patch.object(account_notices, "mark_read"):
            response = self.client.post("/notices/7/read", data={"csrf_token": "test-token", "page": "2"})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.endswith("/my/notices?page=2"))

    def test_account_writes_require_csrf(self):
        for path in ["/notices/7/read", "/my/notices/read-all", "/loans/1/renew"]:
            for token in ["", "wrong", "中文"]:
                with self.subTest(path=path, token=token), patch.object(account, "load_renew_loan") as renew, patch.object(account_notices, "mark_read") as mark:
                    response = self.client.post(path, data={"csrf_token": token}, headers={"Accept": "application/json"})
                self.assertEqual(response.status_code, 400)
                renew.assert_not_called()
                mark.assert_not_called()

    def test_expired_ajax_session_returns_sign_in_link_without_writing(self):
        with self.client.session_transaction() as session:
            session.clear()
        with patch.object(account_notices, "mark_read") as mark:
            response = self.post("/notices/7/read")
        self.assertEqual(response.status_code, 401)
        self.assertIn("/login", response.json["login_url"])
        mark.assert_not_called()

    def test_librarian_cannot_use_reader_notice_actions(self):
        self.sign_in("librarian")
        with patch.object(account_notices, "mark_read") as mark:
            self.assertEqual(self.post("/notices/7/read").status_code, 403)
        mark.assert_not_called()

    def test_database_errors_are_not_empty_notices_or_internal_details(self):
        with patch.object(account_notices, "load_notices", side_effect=RuntimeError("PRIVATE_HOST")):
            response = self.client.get("/my/notices")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"PRIVATE_HOST", response.data)
        self.assertNotIn(b"No notices yet", response.data)

    def test_ajax_renew_returns_confirmed_new_due_date(self):  # 异步续借成功后返回已确认的新到期时间。
        with patch.object(account, "load_renew_loan", return_value=14) as renew, patch.object(
            account, "load_reader_loans", return_value=([{"loan_id": 10, "due_at": "2026-12-20 10:00:00"}], [])
        ) as load:
            response = self.post("/loans/10/renew")
        renew.assert_called_once_with(10, 2, "undergraduate")
        load.assert_called_once_with(2)
        self.assertTrue(response.json["ok"])
        self.assertEqual(response.json["due_at"], "2026-12-20 10:00:00")

    def test_committed_renewal_remains_successful_if_reload_fails(self):  # 续借已提交，即使重新加载失败也不能误报续借失败。
        with patch.object(account, "load_renew_loan", return_value=14) as renew, patch.object(
            account, "load_reader_loans", side_effect=RuntimeError("PRIVATE_HOST")
        ):
            response = self.post("/loans/10/renew")
        renew.assert_called_once()
        self.assertTrue(response.json["ok"])
        self.assertIsNone(response.json["due_at"])
        self.assertNotIn("PRIVATE_HOST", response.get_data(as_text=True))

    def test_ajax_renew_business_failure_and_uncertain_result(self):  # 区分续借规则拒绝和数据库结果无法确认。
        for failure, code, uncertain in [(account.AccountError("Already renewed"), 409, False),
                                         (RuntimeError("PRIVATE_HOST"), 503, True)]:
            with self.subTest(code=code), patch.object(account, "load_renew_loan", side_effect=failure):
                response = self.post("/loans/10/renew")
            self.assertEqual(response.status_code, code)
            self.assertEqual(response.json.get("uncertain", False), uncertain)
            self.assertNotIn("PRIVATE_HOST", response.get_data(as_text=True))

    def test_notice_count_refreshes_when_the_tab_is_visible_again(self):
        source = (Path(__file__).resolve().parents[1] / "app" / "static" / "account.js").read_text(encoding="utf-8")
        self.assertIn("visibilitychange", source)
        self.assertIn("visibilityState", source)
        self.assertNotIn("setInterval", source)
        self.assertNotIn("WebSocket", source)


class NotificationQueryTests(unittest.TestCase):
    def connection(self):
        connection = MagicMock()
        connection.__enter__.return_value = connection
        return connection, connection.cursor.return_value.__enter__.return_value

    def test_foreign_notice_cannot_be_updated(self):
        connection, cursor = self.connection()
        cursor.fetchone.return_value = None
        with patch.object(account_notices, "connect", return_value=connection):
            with self.assertRaises(LookupError):
                account_notices.mark_read(2, 999)
        connection.commit.assert_not_called()
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertEqual(cursor.execute.call_args.args[1], (999, 2))

    def test_mark_all_only_updates_owned_unread_notifications(self):
        connection, cursor = self.connection()
        with patch.object(account_notices, "connect", return_value=connection):
            account_notices.mark_read(2)
        sql, params = cursor.execute.call_args.args
        self.assertIn("user_id = %s AND is_read = 0", sql)
        self.assertEqual(params, (2,))
        connection.commit.assert_called_once()

    def test_notices_page_is_bounded_and_does_not_mutate_reservations(self):
        connection, cursor = self.connection()
        cursor.fetchone.return_value = {"total": 21, "unread": 1}
        cursor.fetchall.return_value = []
        with patch.object(account_notices, "connect", return_value=connection):
            data = account_notices.load_notices(2, 9999)
        self.assertEqual(data["page"], 2)
        self.assertEqual(cursor.execute.call_args.args[1], (2, 20, 20))
        for call in cursor.execute.call_args_list:
            self.assertTrue(call.args[0].strip().startswith("SELECT"))
        connection.commit.assert_not_called()
