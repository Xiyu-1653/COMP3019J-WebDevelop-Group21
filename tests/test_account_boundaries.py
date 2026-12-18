# 验证登录输入、会话时限、评论长度和通知分页的边界情况。
"""Boundary values and rejected input for account fields. No real database writes."""

import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from app.services.account_notices import load_notices
from app.services.account_reviews import ReviewError, create_review


def connection_with(summary):
    connection = MagicMock()
    connection.__enter__.return_value = connection
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = summary
    cursor.fetchall.return_value = []
    return connection, cursor


class LoginBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="boundary-test")
        self.app.logger.disabled = True
        self.addCleanup(setattr, self.app.logger, "disabled", False)
        self.client = self.app.test_client()
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)

    def post_login(self, username, password):
        with self.client.session_transaction() as session:
            session["_account_csrf"] = "test-csrf"
        return self.client.post("/login", data={
            "csrf_token": "test-csrf", "username": username, "password": password,
        })

    def test_username_and_password_length_boundaries(self):
        cases = (
            ("a", "x" * 8, True),
            ("u" * 50, "p" * 1024, True),
            ("", "password", False),
            ("u" * 51, "password", False),
            ("alice", "", False),
            ("alice", "p" * 1025, False),
        )
        for username, password, reaches_database in cases:
            with self.subTest(username_length=len(username), password_length=len(password)), \
                 patch("app.blueprints.auth._find_user", return_value=None) as find:
                response = self.post_login(username, password)
            self.assertEqual(find.called, reaches_database)
            self.assertIn(response.status_code, (400, 401))
            with self.client.session_transaction() as session:
                self.assertNotIn("user_id", session)

    def test_sql_like_username_is_a_parameter_and_does_not_sign_in(self):
        payload = "' OR 1=1 --"
        with patch("app.blueprints.auth._find_user", return_value=None) as find:
            response = self.post_login(payload, "password")
        find.assert_called_once_with(payload)
        self.assertEqual(response.status_code, 401)
        with self.client.session_transaction() as session:
            self.assertNotIn("user_id", session)

    def test_session_is_valid_at_sixty_minutes_and_expires_one_second_later(self):
        serializer = self.app.session_interface.get_signing_serializer(self.app)
        issued = 1_000_000
        with patch("itsdangerous.timed.time.time", return_value=issued):
            cookie = serializer.dumps({
                "user_id": 2, "username": "alice", "role": "reader",
                "reader_category": "undergraduate", "_permanent": True,
            })
        empty = {
            "summary": {"on_loan": 0, "due_soon": 0, "overdue": 0, "ready": 0,
                        "waiting": 0, "unpaid_count": 0, "unpaid_amount": 0},
            "loans": [], "ready": [],
        }
        self.client.set_cookie("session", cookie)
        with patch("itsdangerous.timed.time.time", return_value=issued + 3600), \
             patch("app.blueprints.account.load_reader_dashboard", return_value=empty):
            still_valid = self.client.get("/my")
        self.assertEqual(still_valid.status_code, 200)
        # A second client keeps the original cookie. The first request refreshed its own.
        expired_client = self.app.test_client()
        expired_client.set_cookie("session", cookie)
        with patch("itsdangerous.timed.time.time", return_value=issued + 3601):
            expired = expired_client.get("/my")
        self.assertEqual(expired.status_code, 302)
        self.assertIn("/login", expired.location)


class ReviewBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="boundary-test")
        self.app.logger.disabled = True
        self.addCleanup(setattr, self.app.logger, "disabled", False)
        self.client = self.app.test_client()
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)
        with self.client.session_transaction() as session:
            session.update(
                user_id=2, username="alice", role="reader",
                reader_category="undergraduate", _account_csrf="test-csrf",
            )

    def test_empty_comment_is_stored_as_null_and_over_limit_is_rejected(self):  # 空评论存为 NULL，超长评论被拒绝。
        connection = MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.lastrowid = 4
        cursor.fetchone.side_effect = [
            {"title_id": 1}, None,
            {"review_id": 4, "user_id": 2, "title_id": 1, "rating": 1, "comment": None,
             "created_at": "2026-12-02", "updated_at": "2026-12-02",
             "username": "alice", "title": "Clean Code"},
            {"review_count": 1, "average_rating": 1},
        ]
        with patch("app.services.account_reviews.connect", return_value=connection):
            create_review(2, 1, 1, "")
        insert = next(call for call in cursor.execute.call_args_list if "INSERT INTO review" in call.args[0])
        self.assertEqual(insert.args[1], (2, 1, 1, None))
        with patch("app.services.account_reviews.connect") as connect:
            for rating, comment in ((1, "书" * 1001), (0, "ok"), (6, "ok")):
                with self.subTest(rating=rating, comment_length=len(comment)):
                    with self.assertRaises(ReviewError):
                        create_review(2, 1, rating, comment)
            connect.assert_not_called()

    def test_unknown_and_non_numeric_ids_do_not_write(self):  # 不存在或非数字的编号不能触发写入。
        with patch("app.services.account_reviews.load_title_reviews", return_value=None) as load:
            self.assertEqual(self.client.get("/titles/0/reviews").status_code, 404)
            text_id = self.client.get("/titles/abc/reviews")
        load.assert_called_once_with(0, 2)
        self.assertEqual(text_id.status_code, 404)
        with patch("app.services.account_reviews.update_review", side_effect=LookupError) as update, \
             patch("app.services.account_reviews.delete_review") as delete:
            missing_review = self.client.post(
                "/reviews/0/edit",
                data={"csrf_token": "test-csrf", "rating": "4", "comment": "x"},
                headers={"Accept": "application/json"},
            )
        self.assertEqual(missing_review.status_code, 404)
        update.assert_called_once_with(2, 0, "4", "x")
        delete.assert_not_called()

    def test_comment_payload_is_not_executed_as_sql(self):  # 评论中的 SQL 片段只作为文本保存。
        payload = "'; DROP TABLE review; --"
        connection = MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.lastrowid = 4
        cursor.fetchone.side_effect = [
            {"title_id": 1}, None,
            {"review_id": 4, "user_id": 2, "title_id": 1, "rating": 5, "comment": payload,
             "created_at": "2026-12-02", "updated_at": "2026-12-02",
             "username": "alice", "title": "Clean Code"},
            {"review_count": 1, "average_rating": 5},
        ]
        with patch("app.services.account_reviews.connect", return_value=connection):
            create_review(2, 1, 5, payload)
        insert = next(call for call in cursor.execute.call_args_list if "INSERT INTO review" in call.args[0])
        self.assertNotIn(payload, insert.args[0])
        self.assertEqual(insert.args[1][3], payload)
        self.assertTrue(all("DROP TABLE" not in call.args[0] for call in cursor.execute.call_args_list))


class NoticeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="boundary-test")
        self.app.logger.disabled = True
        self.addCleanup(setattr, self.app.logger, "disabled", False)
        self.client = self.app.test_client()
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)
        with self.client.session_transaction() as session:
            session.update(
                user_id=2, username="alice", role="reader",
                reader_category="undergraduate", _account_csrf="test-csrf",
            )

    def test_page_numbers_are_clamped_and_invalid_pages_start_at_one(self):
        for requested in (0, -5, None, "abc"):
            connection, cursor = connection_with({"total": 0, "unread": 0})
            with self.subTest(page=requested), patch("app.services.account_notices.connect", return_value=connection):
                data = load_notices(2, requested)
            self.assertEqual(data["page"], 1)
            self.assertEqual(data["unread"], 0)
            self.assertEqual(cursor.execute.call_args_list[1].args[1][2], 0)
            connection.commit.assert_not_called()

    def test_route_rejects_bad_pages_without_treating_them_as_an_empty_failure(self):
        payload = {"rows": [], "unread": 0, "page": 1, "pages": 1}
        for page in ("0", "-1", "abc", "999999"):
            with self.subTest(page=page), patch("app.services.account_notices.load_notices", return_value=payload) as load:
                response = self.client.get(f"/my/notices?page={page}")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"temporarily unavailable", response.data)
            self.assertEqual(load.call_args.args[0], 2)

    def test_unknown_notice_id_is_not_found_and_does_not_mark_another_readers_notice(self):
        with patch("app.services.account_notices.mark_read", side_effect=LookupError) as mark, \
             patch("app.services.account_notices.notice_reservation", return_value=None) as load:
            marked = self.client.post(
                "/notices/0/read",
                data={"csrf_token": "test-csrf", "user_id": "9"},
                headers={"Accept": "application/json"},
            )
            viewed = self.client.get("/my/notices/0/reservation?user_id=9")
        self.assertEqual(marked.status_code, 404)
        self.assertEqual(viewed.status_code, 404)
        mark.assert_called_once_with(2, 0)
        load.assert_called_once_with(2, 0)
