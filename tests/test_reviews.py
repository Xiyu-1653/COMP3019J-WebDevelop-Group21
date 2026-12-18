# 验证书评增删改查、评分边界、作者权限、重复提交和页面转义。
"""Book reviews: ownership, validation and safe rendering. No real database writes."""

import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from pymysql.err import IntegrityError

from app import create_app
from app.services.account_reviews import (
    ReviewError,
    create_review,
    delete_review,
    load_my_reviews,
    load_title_reviews,
    update_review,
)


def mock_connection():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.lastrowid = 15
    cursor.rowcount = 1
    return connection, cursor


def review_row(**overrides):
    row = {
        "review_id": 15,
        "user_id": 2,
        "title_id": 1,
        "rating": 5,
        "comment": "Nice",
        "created_at": datetime(2026, 12, 2, 10, 0),
        "updated_at": datetime(2026, 12, 2, 10, 0),
        "username": "alice",
        "title": "Clean Code",
    }
    row.update(overrides)
    return row


class ReviewServiceTests(unittest.TestCase):
    def setUp(self):
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_reader_can_create_a_review_at_either_rating_boundary(self):  # 评分下限 1 分和上限 5 分都能保存。
        for rating in (1, 5):
            with self.subTest(rating=rating):
                connection, cursor = mock_connection()
                cursor.fetchone.side_effect = [
                    {"title_id": 1},
                    None,
                    review_row(rating=rating, comment="Nice"),
                    {"review_count": 1, "average_rating": rating},
                ]
                with patch("app.services.account_reviews.connect", return_value=connection):
                    result = create_review(2, 1, f"  {rating}  ", "  Nice  ")
                insert = next(call for call in cursor.execute.call_args_list if "INSERT INTO review" in call.args[0])
                self.assertEqual(insert.args[1], (2, 1, rating, "Nice"))
                self.assertNotIn("Nice", insert.args[0])
                self.assertEqual(result["review"]["comment"], "Nice")
                self.assertNotIn("user_id", result["review"])
                self.assertTrue(result["review"]["mine"])
                self.assertEqual(result["average_rating"], rating)
                connection.commit.assert_called_once()

    def test_rating_outside_1_to_5_is_rejected_before_the_database(self):  # 评分超出范围时不访问数据库。
        for rating in (0, 6, -1, "9", "0", "abc", None, "", "1.5", True):
            with self.subTest(rating=rating), patch("app.services.account_reviews.connect") as connect:
                with self.assertRaises(ReviewError) as caught:
                    create_review(2, 1, rating, "Hello")
                self.assertEqual(caught.exception.status, 400)
                connect.assert_not_called()

    def test_comment_over_1000_characters_is_rejected(self):  # 评论超过 1000 个字符时拒绝保存。
        with patch("app.services.account_reviews.connect") as connect:
            with self.assertRaises(ReviewError) as caught:
                create_review(2, 1, 5, "书" * 1001)
        self.assertIn("1000", str(caught.exception))
        connect.assert_not_called()

    def test_comment_of_1000_characters_is_stored(self):  # 评论刚好 1000 个字符时可以保存。
        comment = "书" * 1000
        connection, cursor = mock_connection()
        cursor.fetchone.side_effect = [
            {"title_id": 1}, None, review_row(comment=comment),
            {"review_count": 1, "average_rating": 5},
        ]
        with patch("app.services.account_reviews.connect", return_value=connection):
            create_review(2, 1, 5, comment)
        insert = next(call for call in cursor.execute.call_args_list if "INSERT INTO review" in call.args[0])
        self.assertEqual(insert.args[1][3], comment)

    def test_duplicate_review_is_rejected_before_insert(self):  # 插入前发现已有书评时拒绝重复发表。
        connection, cursor = mock_connection()
        cursor.fetchone.side_effect = [{"title_id": 1}, {"review_id": 4}]
        with patch("app.services.account_reviews.connect", return_value=connection):
            with self.assertRaises(ReviewError) as caught:
                create_review(2, 1, 5, "Again")
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("already reviewed", str(caught.exception))
        self.assertFalse(any("INSERT" in call.args[0] for call in cursor.execute.call_args_list))
        connection.commit.assert_not_called()

    def test_unique_constraint_is_the_concurrency_guard(self):  # 并发插入触发唯一约束时返回重复评价提示。
        connection, cursor = mock_connection()
        cursor.fetchone.side_effect = [{"title_id": 1}, None]

        def execute(sql, params=None):
            if "INSERT INTO review" in sql:
                raise IntegrityError(1062, "Duplicate entry for uk_review_user_title")

        cursor.execute.side_effect = execute
        with patch("app.services.account_reviews.connect", return_value=connection):
            with self.assertRaises(ReviewError) as caught:
                create_review(2, 1, 5, "Again")
        self.assertEqual(caught.exception.status, 409)
        self.assertNotIn("uk_review_user_title", str(caught.exception))
        connection.commit.assert_not_called()
        connection.rollback.assert_called()

    def test_missing_title_cannot_be_reviewed(self):  # 不能评价不存在的书目。
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = None
        with patch("app.services.account_reviews.connect", return_value=connection):
            with self.assertRaises(ReviewError) as caught:
                create_review(2, 99, 5, "Hello")
        self.assertEqual(caught.exception.status, 404)
        self.assertFalse(any("INSERT" in call.args[0] for call in cursor.execute.call_args_list))
        connection.commit.assert_not_called()

    def test_reader_can_update_their_own_review(self):  # 读者可以修改自己的书评。
        connection, cursor = mock_connection()
        cursor.fetchone.side_effect = [
            {"title_id": 1},
            review_row(comment="Edited", rating=4),
            {"review_count": 1, "average_rating": 4},
        ]
        with patch("app.services.account_reviews.connect", return_value=connection):
            result = update_review(2, 15, 4, "Edited")
        update = next(call for call in cursor.execute.call_args_list if "UPDATE review" in call.args[0])
        self.assertIn("review_id = %s AND user_id = %s", update.args[0])
        self.assertEqual(update.args[1], (4, "Edited", 15, 2))
        self.assertEqual(result["review"]["comment"], "Edited")
        connection.commit.assert_called_once()

    def test_reader_cannot_update_someone_elses_review(self):  # 不能修改其他读者的书评。
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = None
        with patch("app.services.account_reviews.connect", return_value=connection):
            with self.assertRaises(LookupError):
                update_review(2, 8, 4, "Stolen")
        sql, params = cursor.execute.call_args.args
        self.assertIn("review_id = %s AND user_id = %s", sql)
        self.assertEqual(params, (8, 2))
        self.assertFalse(any("UPDATE" in call.args[0] for call in cursor.execute.call_args_list))
        connection.commit.assert_not_called()

    def test_reader_can_delete_their_own_review(self):  # 读者可以删除自己的书评。
        connection, cursor = mock_connection()
        cursor.fetchone.side_effect = [{"title_id": 1}, {"review_count": 0, "average_rating": None}]
        with patch("app.services.account_reviews.connect", return_value=connection):
            result = delete_review(2, 15)
        delete = next(call for call in cursor.execute.call_args_list if "DELETE FROM review" in call.args[0])
        self.assertEqual(delete.args[1], (15, 2))
        self.assertEqual(result["review_count"], 0)
        connection.commit.assert_called_once()

    def test_reader_cannot_delete_someone_elses_review(self):  # 不能删除其他读者的书评。
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = None
        with patch("app.services.account_reviews.connect", return_value=connection):
            with self.assertRaises(LookupError):
                delete_review(2, 8)
        self.assertFalse(any("DELETE" in call.args[0] for call in cursor.execute.call_args_list))
        connection.commit.assert_not_called()

    def test_title_reviews_are_parameterised_and_do_not_expose_the_account(self):  # 查询使用参数绑定，公开结果不泄露账户信息。
        connection, cursor = mock_connection()
        cursor.fetchone.return_value = {"title_id": 1, "title": "Clean Code", "author": "Robert"}
        cursor.fetchall.return_value = [
            review_row(user_id=2, rating=5),
            review_row(review_id=16, user_id=3, username="bob", rating=4, comment="Fair"),
        ]
        with patch("app.services.account_reviews.connect", return_value=connection):
            data = load_title_reviews(1, 2)
        for call in cursor.execute.call_args_list:
            sql, params = call.args
            self.assertTrue(sql.lstrip().startswith("SELECT"))
            self.assertNotIn("password", sql)
            self.assertEqual(params, (1,))
        self.assertEqual(data["review_count"], 2)
        self.assertEqual(data["average_rating"], 4.5)
        self.assertTrue(data["reviews"][0]["mine"])
        self.assertFalse(data["reviews"][1]["mine"])
        self.assertNotIn("user_id", data["reviews"][0])
        connection.commit.assert_not_called()

    def test_my_reviews_are_limited_to_the_requested_user(self):  # 我的书评只返回指定用户的记录。
        connection, cursor = mock_connection()
        cursor.fetchall.return_value = [review_row()]
        with patch("app.services.account_reviews.connect", return_value=connection):
            rows = load_my_reviews(2)
        sql, params = cursor.execute.call_args.args
        self.assertIn("r.user_id = %s", sql)
        self.assertEqual(params, (2,))
        self.assertEqual(rows[0]["title"], "Clean Code")
        connection.commit.assert_not_called()


class ReviewRouteTests(unittest.TestCase):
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

    def post(self, path, data=None, json=True):
        payload = {"csrf_token": "test-csrf"}
        if data:
            payload.update(data)
        headers = {"Accept": "application/json"} if json else {}
        return self.client.post(path, data=payload, headers=headers)

    def test_new_and_existing_routes_are_registered(self):  # 确认新增路由与原有路由均已注册。
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        for path in (
            "/login", "/logout", "/my", "/my/loans", "/my/fees", "/my/notices",
            "/my/reservations", "/loans/<int:loan_id>/renew", "/desk/borrow", "/desk/return",
            "/titles/<int:title_id>/reviews", "/my/reviews",
            "/reviews/<int:review_id>/edit", "/reviews/<int:review_id>/delete",
            "/my/settings", "/my/settings/password",
        ):
            with self.subTest(path=path):
                self.assertIn(path, rules)

    def test_anonymous_visitors_cannot_read_or_write_reviews(self):  # 未登录用户不能查看或提交书评。
        with patch("app.services.account_reviews.load_title_reviews") as load, \
             patch("app.services.account_reviews.create_review") as create:
            reading = self.client.get("/titles/1/reviews")
            writing = self.client.post(
                "/titles/1/reviews",
                data={"rating": "5", "user_id": "2"},
                headers={"Accept": "application/json"},
            )
        self.assertIn("/login", reading.location)
        self.assertEqual(writing.status_code, 401)
        load.assert_not_called()
        create.assert_not_called()

    def test_create_uses_the_session_user_and_ignores_a_submitted_id(self):  # 伪造表单用户编号不会改变书评作者。
        self.sign_in()
        saved = {
            "review": review_row(comment="Hello"),
            "review_count": 1, "average_rating": 5, "title_id": 1,
        }
        saved["review"] = {key: value for key, value in saved["review"].items() if key != "user_id"}
        saved["review"]["created_at"] = "2026-12-02 10:00:00"
        saved["review"]["updated_at"] = "2026-12-02 10:00:00"
        saved["review"]["mine"] = True
        with patch("app.services.account_reviews.create_review", return_value=saved) as create:
            response = self.post("/titles/1/reviews", {"rating": "5", "comment": "Hello", "user_id": "999"})
        create.assert_called_once_with(2, 1, "5", "Hello")
        self.assertTrue(response.json["ok"])
        self.assertNotIn("999", response.get_data(as_text=True))

    def test_create_form_works_without_javascript(self):  # 禁用脚本后仍能通过表单发表书评。
        self.sign_in()
        with patch("app.services.account_reviews.create_review", return_value={"review": {}, "title_id": 1}) as create:
            response = self.post(
                "/titles/1/reviews",
                {"rating": "5", "comment": "Hello", "user_id": "999", "return_to": "title"},
                json=False,
            )
        create.assert_called_once_with(2, 1, "5", "Hello")
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.endswith("/titles/1/reviews"))

    def test_invalid_rating_is_rejected_and_the_draft_is_escaped(self):  # 评分无效时拒绝提交，回显草稿时转义特殊字符。
        self.sign_in()
        page = {
            "title": {"title_id": 1, "title": "Clean Code", "author": "Robert"},
            "reviews": [], "review_count": 0, "average_rating": None,
        }
        comment = "</textarea><script>alert(1)</script>"
        with patch("app.services.account_reviews.load_title_reviews", return_value=page) as load:
            response = self.post(
                "/titles/1/reviews",
                {"rating": "9", "comment": comment, "user_id": "999"},
                json=False,
            )
        load.assert_called_once_with(1, 2)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Choose a rating from 1 to 5.", response.data)
        self.assertNotIn(b"<script>alert(1)</script>", response.data)
        self.assertIn(b"&lt;/textarea&gt;&lt;script&gt;", response.data)

    def test_review_html_is_escaped(self):  # 书评中的 HTML 按普通文本显示。
        self.sign_in()
        nasty = "</textarea><script>alert(1)</script>"
        page = {
            "title": {"title_id": 1, "title": "Clean Code", "author": "Robert"},
            "reviews": [{
                "review_id": 3, "title_id": 1, "username": "<b>eve</b>", "title": "Clean Code",
                "rating": 5, "comment": nasty, "created_at": "2026-12-01",
                "updated_at": "2026-12-01", "mine": True,
            }],
            "review_count": 1, "average_rating": 5,
        }
        with patch("app.services.account_reviews.load_title_reviews", return_value=page):
            response = self.client.get("/titles/1/reviews")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"<script>alert(1)</script>", response.data)
        self.assertIn(b"&lt;script&gt;alert(1)&lt;/script&gt;", response.data)
        self.assertIn(b"&lt;b&gt;eve&lt;/b&gt;", response.data)
        self.assertIn(b"data-review-edit", response.data)
        self.assertNotIn(b"data-review-create>", response.data)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_librarian_can_read_reviews_but_cannot_write_them(self):  # 馆员可以查看书评但不能发表或修改。
        self.sign_in("librarian", 1)
        page = {
            "title": {"title_id": 1, "title": "Clean Code", "author": "Robert"},
            "reviews": [{
                "review_id": 3, "title_id": 1, "username": "alice", "title": "Clean Code",
                "rating": 5, "comment": "Helpful", "created_at": "2026-12-01",
                "updated_at": "2026-12-01", "mine": True,
            }],
            "review_count": 1, "average_rating": 5,
        }
        with patch("app.services.account_reviews.load_title_reviews", return_value=page) as load, \
             patch("app.services.account_reviews.create_review") as create:
            reading = self.client.get("/titles/1/reviews")
            writing = self.post("/titles/1/reviews", {"rating": "5", "comment": "No", "user_id": "2"})
        load.assert_called_once_with(1, 1)
        self.assertEqual(reading.status_code, 200)
        self.assertIn(b"Helpful", reading.data)
        self.assertNotIn(b"data-review-create>", reading.data)
        self.assertNotIn(b"data-review-edit", reading.data)
        create.assert_not_called()
        self.assertEqual(writing.status_code, 403)

    def test_missing_or_wrong_csrf_token_does_not_write(self):  # 令牌缺失或错误时不执行写入。
        self.sign_in()
        paths = (
            ("/titles/1/reviews", {"rating": "5", "comment": "Hi"}),
            ("/reviews/4/edit", {"rating": "4", "comment": "Hi"}),
            ("/reviews/4/delete", {}),
        )
        for path, data in paths:
            for token in ("", "wrong"):
                with self.subTest(path=path, token=token), \
                     patch("app.services.account_reviews.create_review") as create, \
                     patch("app.services.account_reviews.update_review") as update, \
                     patch("app.services.account_reviews.delete_review") as delete:
                    response = self.client.post(
                        path,
                        data={"csrf_token": token, **data},
                        headers={"Accept": "application/json"},
                    )
                self.assertEqual(response.status_code, 400)
                create.assert_not_called()
                update.assert_not_called()
                delete.assert_not_called()

    def test_reader_cannot_edit_or_delete_another_review_through_the_url(self):  # 修改网址中的编号也不能编辑或删除他人的书评。
        self.sign_in()
        with patch("app.services.account_reviews.update_review", side_effect=LookupError) as update:
            editing = self.post("/reviews/8/edit", {"rating": "4", "comment": "stolen", "user_id": "3"})
        with patch("app.services.account_reviews.delete_review", side_effect=LookupError) as delete:
            deleting = self.post("/reviews/8/delete", {"user_id": "3"})
        update.assert_called_once_with(2, 8, "4", "stolen")
        delete.assert_called_once_with(2, 8)
        self.assertEqual(editing.status_code, 404)
        self.assertEqual(deleting.status_code, 404)
        self.assertNotIn("stolen", editing.get_data(as_text=True))
        self.assertNotIn("3", editing.get_data(as_text=True))

    def test_delete_form_returns_to_my_reviews_without_javascript(self):  # 禁用脚本后删除成功仍能返回我的书评。
        self.sign_in()
        with patch("app.services.account_reviews.delete_review", return_value={"review_id": 4, "title_id": 1}) as delete:
            response = self.post("/reviews/4/delete", {"return_to": "mine", "user_id": "999"}, json=False)
        delete.assert_called_once_with(2, 4)
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.endswith("/my/reviews"))

    def test_my_reviews_uses_the_session_and_escapes_the_book_title(self):  # 按会话身份加载书评并转义书名。
        self.sign_in()
        rows = [{
            "review_id": 4, "title_id": 1, "username": "", "title": "<i>Clean Code</i>",
            "rating": 5, "comment": "Hello", "created_at": "2026-12-02",
            "updated_at": "2026-12-02", "mine": True,
        }]
        with patch("app.services.account_reviews.load_my_reviews", return_value=rows) as load:
            response = self.client.get("/my/reviews?user_id=999")
        load.assert_called_once_with(2)
        self.assertIn(b"View book reviews", response.data)
        self.assertIn(b"&lt;i&gt;Clean Code&lt;/i&gt;", response.data)
        self.assertNotIn(b"<i>Clean Code</i>", response.data)

    def test_database_errors_are_not_reported_as_an_empty_list(self):  # 数据库异常时不能把书评列表显示为空。
        self.sign_in()
        with patch("app.services.account_reviews.load_title_reviews", side_effect=RuntimeError("PRIVATE_DB_HOST")):
            listing = self.client.get("/titles/1/reviews")
        with patch("app.services.account_reviews.create_review", side_effect=RuntimeError("PRIVATE_DB_HOST")):
            writing = self.post("/titles/1/reviews", {"rating": "5", "comment": "Hi"})
        self.assertEqual(listing.status_code, 503)
        self.assertEqual(writing.status_code, 503)
        for response in (listing, writing):
            body = response.get_data(as_text=True)
            self.assertNotIn("PRIVATE_DB_HOST", body)
            self.assertNotIn("Traceback", body)
        self.assertNotIn(b"No reviews yet", listing.data)
        self.assertIn(b"temporarily unavailable", listing.data)

    def test_missing_book_is_not_found(self):  # 访问不存在的书目时返回 404。
        self.sign_in()
        with patch("app.services.account_reviews.load_title_reviews", return_value=None):
            self.assertEqual(self.client.get("/titles/404/reviews").status_code, 404)

    def test_librarian_cannot_open_my_reviews(self):  # 馆员不能进入读者的个人书评页。
        self.sign_in("librarian", 1)
        with patch("app.services.account_reviews.load_my_reviews") as load:
            response = self.client.get("/my/reviews")
        load.assert_not_called()
        self.assertTrue(response.location.endswith("/desk"))

    def test_title_page_links_to_its_reviews(self):  # 书目详情页提供对应的书评入口。
        self.sign_in()
        queries = MagicMock()
        queries.get_title.return_value = {
            "title_id": 4, "title": "Clean Code", "author": "Robert", "isbn": "978",
            "category": "Computing", "description": "A book", "has_digital_version": 0,
            "cover_url": "", "total_copies": 1, "available_copies": 1,
        }
        queries.get_copies_for_title.return_value = []
        with patch("app.blueprints.catalogue.load_catalogue", return_value={"connect": MagicMock(), "queries": queries}):
            response = self.client.get("/title/4")
        self.assertEqual(response.status_code, 200)
        self.assertIn("/titles/4/reviews", response.get_data(as_text=True))

    def test_review_script_does_not_write_raw_html(self):  # 前端不能把用户输入直接写成 HTML。
        source = (Path(__file__).resolve().parents[1] / "app" / "static" / "reviews.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", source)
        self.assertNotIn("insertAdjacentHTML", source)
        self.assertIn("textContent", source)
