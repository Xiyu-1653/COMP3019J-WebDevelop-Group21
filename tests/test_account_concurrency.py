# 在独立 MySQL 测试库中验证并发改密、书评写入和通知更新后的数据一致性。
"""Opt-in MySQL races for accounts.

These tests are skipped unless both are set:

    RUN_ACCOUNT_DB_TESTS=1
    ACCOUNT_TEST_DATABASE_URL=mysql+pymysql://USER:PASSWORD@HOST:3306/knowbook_account_test

The database name must be different from the application database and contain
"test". Fixture rows are removed afterwards. The demo database is never used.
"""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pymysql
from werkzeug.security import check_password_hash, generate_password_hash

from app.services.account_notices import load_notices, mark_read, notice_reservation, unread_count
from app.services.account_reviews import ReviewError, create_review, delete_review, update_review
from app.services.account_settings import PasswordError, update_password
from app.services.account_summary import load_reader_dashboard

RUN_FLAG = "RUN_ACCOUNT_DB_TESTS"
URL_ENV = "ACCOUNT_TEST_DATABASE_URL"


# 只有显式开启测试并提供测试库地址时才运行。
def _selected():
    return os.environ.get(RUN_FLAG) == "1" and bool(os.environ.get(URL_ENV, "").strip())


# 等所有线程到齐后一起执行，收集每个操作的返回值或异常。
def _race(actions):
    """Start every action only after all threads are waiting. No sleep."""
    barrier = Barrier(len(actions))

    def run(action):
        barrier.wait(timeout=10)
        try:
            return action()
        except Exception as exc:
            return exc

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(run, actions))


@unittest.skipUnless(
    _selected(),
    "Set RUN_ACCOUNT_DB_TESTS=1 and ACCOUNT_TEST_DATABASE_URL to a dedicated test database",
)
class AccountDatabaseTests(unittest.TestCase):
    original_url = None

    # 检查测试库名称与应用库隔离，避免测试数据写入业务库。
    @classmethod
    def setUpClass(cls):
        from app.db import load_env, parse_database_url
        from scripts.init_db import split_sql
        from pathlib import Path

        load_env()
        test_url = os.environ[URL_ENV].strip()
        app_url = os.environ.get("DATABASE_URL", "").strip()
        test_name = parse_database_url(test_url)["database"]
        app_name = parse_database_url(app_url)["database"] if app_url else ""
        if test_name == app_name or "test" not in test_name.lower():
            raise unittest.SkipTest(
                "Refusing to run account database tests against the application database."
            )
        try:
            _ensure_schema(parse_database_url(test_url), split_sql, Path(__file__).resolve().parents[1])
        except pymysql.err.OperationalError as exc:
            raise unittest.SkipTest(
                f"Dedicated test database is not available (MySQL {exc.args[0]})."
            ) from exc
        cls.original_url = app_url
        os.environ["DATABASE_URL"] = test_url
        from app import create_app
        cls.app = create_app()
        cls.app.config.update(TESTING=True, SECRET_KEY="account-concurrency")
        cls.app.logger.disabled = True

    @classmethod
    def tearDownClass(cls):
        if cls.original_url:
            os.environ["DATABASE_URL"] = cls.original_url
        elif "DATABASE_URL" in os.environ and os.environ.get(URL_ENV):
            os.environ.pop("DATABASE_URL", None)

    def setUp(self):
        from app.db import connect
        self.connect = connect
        self.token = uuid4().hex[:12]
        self.users = []
        self.titles = []
        self.copies = []
        self.loans = []

    # 每轮测试后清理本轮创建的数据，避免影响下一轮。
    def tearDown(self):
        with self.connect() as connection, connection.cursor() as cursor:
            for user_id in self.users:
                cursor.execute("DELETE FROM review WHERE user_id = %s", (user_id,))
                cursor.execute("DELETE FROM notification WHERE user_id = %s", (user_id,))
            for loan_id in self.loans:
                cursor.execute("DELETE FROM fee WHERE loan_id = %s", (loan_id,))
                cursor.execute("DELETE FROM loan WHERE loan_id = %s", (loan_id,))
            for user_id in self.users:
                cursor.execute("DELETE FROM reservation WHERE reader_id = %s", (user_id,))
            for copy_id in self.copies:
                cursor.execute("DELETE FROM copy WHERE copy_id = %s", (copy_id,))
            for title_id in self.titles:
                cursor.execute("DELETE FROM title WHERE title_id = %s", (title_id,))
            for user_id in self.users:
                cursor.execute("DELETE FROM user WHERE user_id = %s", (user_id,))
            connection.commit()

    def add_user(self, suffix, password="old-password", role="reader"):
        username = f"{self.token}{suffix}"[:50]
        category = "undergraduate" if role == "reader" else None
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO user (username, password_hash, role, reader_category)
                VALUES (%s, %s, %s, %s)
                """,
                (username, generate_password_hash(password), role, category),
            )
            user_id = cursor.lastrowid
            connection.commit()
        self.users.append(user_id)
        return user_id

    def add_title(self, suffix="t"):
        isbn = f"{self.token}{suffix}"[:20]
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO title (isbn, title, author, category) VALUES (%s, %s, 'Tester', 'Test')",
                (isbn, f"Fixture {self.token} {suffix}"),
            )
            title_id = cursor.lastrowid
            connection.commit()
        self.titles.append(title_id)
        return title_id

    def add_copy(self, title_id, status="available"):
        barcode = f"{self.token}-{len(self.copies)}"[:32]
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO copy (title_id, barcode, status) VALUES (%s, %s, %s)",
                (title_id, barcode, status),
            )
            copy_id = cursor.lastrowid
            connection.commit()
        self.copies.append(copy_id)
        return copy_id

    def add_loan(self, reader_id, copy_id, due_sql="DATE_ADD(NOW(), INTERVAL 10 DAY)", returned=False):
        returned_sql = "NOW()" if returned else "NULL"
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO loan (reader_id, copy_id, borrowed_at, due_at, returned_at, renewal_count)
                VALUES (%s, %s, DATE_SUB(NOW(), INTERVAL 1 DAY), {due_sql}, {returned_sql}, 0)
                """,
                (reader_id, copy_id),
            )
            loan_id = cursor.lastrowid
            connection.commit()
        self.loans.append(loan_id)
        return loan_id

    def add_waiting_reservation(self, reader_id, title_id):
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO reservation (reader_id, title_id, status) VALUES (%s, %s, 'waiting')",
                (reader_id, title_id),
            )
            reservation_id = cursor.lastrowid
            connection.commit()
        return reservation_id

    def add_notice(self, user_id, reservation_id, message):
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO notification (user_id, reservation_id, message) VALUES (%s, %s, %s)",
                (user_id, reservation_id, message),
            )
            notice_id = cursor.lastrowid
            connection.commit()
        return notice_id

    def client(self, user_id):
        browser = self.app.test_client()
        with browser.session_transaction() as session:
            session.update(
                user_id=user_id, username=f"user{user_id}", role="reader",
                reader_category="undergraduate", _account_csrf=f"csrf-{user_id}",
            )
        return browser

    def review_rows(self, title_id):
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT user_id, rating, comment FROM review WHERE title_id = %s ORDER BY user_id, review_id",
                (title_id,),
            )
            return cursor.fetchall()

    def test_one_user_cannot_save_two_reviews_of_the_same_book(self):  # 同一读者同时评价同一本书只能保存一条。
        reader = self.add_user("a")
        title_id = self.add_title()
        alice = self.client(reader)
        bob = self.client(reader)

        def post(browser, comment):
            return browser.post(
                f"/titles/{title_id}/reviews",
                data={"csrf_token": f"csrf-{reader}", "rating": "5", "comment": comment},
                headers={"Accept": "application/json"},
            ).status_code

        statuses = _race([lambda: post(alice, "first"), lambda: post(bob, "second")])
        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(409), 1)
        rows = self.review_rows(title_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["user_id"], reader)
        self.assertIn(rows[0]["comment"], ("first", "second"))

    def test_repeat_create_after_a_saved_review_does_not_duplicate_it(self):  # 重复提交已保存的书评不会产生副本。
        reader = self.add_user("a")
        title_id = self.add_title()
        create_review(reader, title_id, 5, "saved")
        with self.assertRaises(ReviewError) as caught:
            create_review(reader, title_id, 4, "again")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.review_rows(title_id)), 1)
        self.assertEqual(self.review_rows(title_id)[0]["comment"], "saved")

    def test_different_readers_can_review_one_book_at_the_same_time(self):  # 不同读者可同时评价同一本书。
        first = self.add_user("a")
        second = self.add_user("b")
        title_id = self.add_title()
        results = _race([
            lambda: create_review(first, title_id, 5, "alpha"),
            lambda: create_review(second, title_id, 4, "beta"),
        ])
        self.assertTrue(all(isinstance(item, dict) for item in results))
        rows = self.review_rows(title_id)
        self.assertEqual({(row["user_id"], row["comment"]) for row in rows},
                         {(first, "alpha"), (second, "beta")})

    def test_reviews_of_different_books_do_not_block_each_other(self):  # 不同书目的评价可以分别保存。
        reader = self.add_user("a")
        first = self.add_title("a")
        second = self.add_title("b")
        results = _race([
            lambda: create_review(reader, first, 2, "one"),
            lambda: create_review(reader, second, 3, "two"),
        ])
        self.assertTrue(all(isinstance(item, dict) for item in results))
        self.assertEqual(len(self.review_rows(first)), 1)
        self.assertEqual(len(self.review_rows(second)), 1)

    def test_concurrent_edits_keep_one_complete_review(self):  # 并发编辑后保留一次完整的修改。
        reader = self.add_user("a")
        title_id = self.add_title()
        review_id = create_review(reader, title_id, 3, "original")["review"]["review_id"]
        results = _race([
            lambda: update_review(reader, review_id, 5, "AAAA"),
            lambda: update_review(reader, review_id, 1, "BBBB"),
        ])
        self.assertTrue(all(isinstance(item, dict) for item in results))
        rows = self.review_rows(title_id)
        self.assertEqual(len(rows), 1)
        self.assertIn((rows[0]["rating"], rows[0]["comment"]), ((5, "AAAA"), (1, "BBBB")))

    def test_edit_and_delete_leave_no_partial_review(self):  # 编辑和删除同时发生时不留下残缺记录。
        reader = self.add_user("a")
        title_id = self.add_title()
        review_id = create_review(reader, title_id, 5, "going")["review"]["review_id"]
        _race([
            lambda: update_review(reader, review_id, 1, "changed"),
            lambda: delete_review(reader, review_id),
        ])
        self.assertEqual(self.review_rows(title_id), ())

    def test_deleting_twice_leaves_the_review_absent(self):  # 重复删除后书评仍不存在。
        reader = self.add_user("a")
        title_id = self.add_title()
        review_id = create_review(reader, title_id, 5, "once")["review"]["review_id"]
        delete_review(reader, review_id)
        with self.assertRaises(LookupError):
            delete_review(reader, review_id)
        self.assertEqual(self.review_rows(title_id), ())

    def test_deleted_review_cannot_be_edited_from_a_stale_page(self):  # 旧页面不能重新编辑已删除的书评。
        reader = self.add_user("a")
        title_id = self.add_title()
        review_id = create_review(reader, title_id, 5, "old")["review"]["review_id"]
        delete_review(reader, review_id)
        browser = self.client(reader)
        response = browser.post(
            f"/reviews/{review_id}/edit",
            data={"csrf_token": f"csrf-{reader}", "rating": "4", "comment": "stale"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.review_rows(title_id), ())

    def test_only_one_password_change_from_the_same_old_password_commits(self):  # 两个请求同时用旧密码改密，只允许一个成功，并核对最终保存的密码。
        reader = self.add_user("a", password="old-password")
        results = _race([
            lambda: update_password(reader, "old-password", "new-password-a", "new-password-a"),
            lambda: update_password(reader, "old-password", "new-password-b", "new-password-b"),
        ])
        successes = [item for item in results if item is None]
        failures = [item for item in results if isinstance(item, PasswordError)]
        self.assertEqual(len(successes) + len(failures), 2)
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT password_hash FROM user WHERE user_id = %s", (reader,))
            stored = cursor.fetchone()["password_hash"]
        self.assertFalse(check_password_hash(stored, "old-password"))
        winners = [password for password in ("new-password-a", "new-password-b")
                   if check_password_hash(stored, password)]
        self.assertEqual(len(winners), 1)

    def test_repeat_and_overlapping_notice_reads_stay_consistent(self):
        reader = self.add_user("a")
        other = self.add_user("b")
        title_id = self.add_title()
        own_reservation = self.add_waiting_reservation(reader, title_id)
        other_reservation = self.add_waiting_reservation(other, title_id)
        first = self.add_notice(reader, own_reservation, "First")
        second = self.add_notice(reader, own_reservation, "Second")
        foreign = self.add_notice(other, other_reservation, "Foreign")
        mark_read(reader, first)
        mark_read(reader, first)
        _race([
            lambda: mark_read(reader, second),
            lambda: mark_read(reader),
            lambda: unread_count(other),
        ])
        self.assertEqual(unread_count(reader), 0)
        self.assertEqual(unread_count(other), 1)
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT notification_id, is_read FROM notification WHERE user_id = %s ORDER BY notification_id",
                (reader,),
            )
            own = cursor.fetchall()
            cursor.execute("SELECT is_read FROM notification WHERE notification_id = %s", (foreign,))
            foreign_row = cursor.fetchone()
        self.assertEqual([row["is_read"] for row in own], [1, 1])
        self.assertEqual(foreign_row["is_read"], 0)
        self.assertGreaterEqual(unread_count(reader), 0)

    def test_mark_all_does_not_invent_a_negative_unread_count_when_a_notice_arrives(self):
        reader = self.add_user("a")
        title_id = self.add_title()
        reservation_id = self.add_waiting_reservation(reader, title_id)
        existing = self.add_notice(reader, reservation_id, "Already here")

        def arrive():
            return self.add_notice(reader, reservation_id, "Arrived during mark-all")

        _race([lambda: mark_read(reader), arrive])
        total = unread_count(reader)
        self.assertIn(total, (0, 1))
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT notification_id, is_read FROM notification WHERE user_id = %s",
                (reader,),
            )
            rows = cursor.fetchall()
        self.assertEqual(len(rows), 2)
        existing_row = next(row for row in rows if row["notification_id"] == existing)
        self.assertEqual(existing_row["is_read"], 1)
        self.assertEqual(sum(row["is_read"] == 0 for row in rows), total)

    def test_readers_only_see_their_own_notices(self):
        first = self.add_user("a")
        second = self.add_user("b")
        title_id = self.add_title()
        first_reservation = self.add_waiting_reservation(first, title_id)
        second_reservation = self.add_waiting_reservation(second, title_id)
        self.add_notice(first, first_reservation, "Only first")
        self.add_notice(second, second_reservation, "Only second")
        counts = _race([lambda: unread_count(first), lambda: unread_count(second)])
        self.assertEqual(counts, [1, 1])
        first_page = load_notices(first, 1)
        self.assertEqual([row["message"] for row in first_page["rows"]], ["Only first"])
        self.assertEqual(first_page["unread"], 1)

    def test_notice_follows_the_reservation_status_instead_of_the_old_message(self):
        reader = self.add_user("a")
        title_id = self.add_title()
        copy_id = self.add_copy(title_id, status="reserved")
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO reservation
                    (reader_id, title_id, allocated_copy_id, status, collect_deadline)
                VALUES (%s, %s, %s, 'ready', DATE_SUB(NOW(), INTERVAL 1 DAY))
                """,
                (reader, title_id, copy_id),
            )
            reservation_id = cursor.lastrowid
            connection.commit()
        notice_id = self.add_notice(reader, reservation_id, "Your copy is ready.")
        self.assertEqual(notice_reservation(reader, notice_id)["current_status"], "expired")
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE reservation
                SET status = 'fulfilled', allocated_copy_id = NULL, collect_deadline = NULL
                WHERE reservation_id = %s AND reader_id = %s
                """,
                (reservation_id, reader),
            )
            connection.commit()
        self.assertEqual(notice_reservation(reader, notice_id)["current_status"], "fulfilled")

    def test_empty_notice_list_is_zero_rather_than_a_failure(self):
        reader = self.add_user("a")
        self.assertEqual(unread_count(reader), 0)
        page = load_notices(reader, 1)
        self.assertEqual(page["rows"], ())
        self.assertEqual(page["unread"], 0)
        self.assertEqual(page["page"], 1)

    def test_stale_renew_buttons_follow_the_current_loan_and_reservation(self):  # 模拟旧续借按钮。已还、已逾期或有人排队时均拒绝，续借次数保持为零。
        from app.services.circulation_renewal import AccountError, load_renew_loan

        reader = self.add_user("a")
        other = self.add_user("b")
        title_id = self.add_title()
        returned_copy = self.add_copy(title_id, "borrowed")
        overdue_copy = self.add_copy(title_id, "borrowed")
        reserved_copy = self.add_copy(title_id, "borrowed")
        returned_loan = self.add_loan(reader, returned_copy, returned=True)
        overdue_loan = self.add_loan(reader, overdue_copy, due_sql="DATE_SUB(NOW(), INTERVAL 1 DAY)")
        reserved_loan = self.add_loan(reader, reserved_copy)
        self.add_waiting_reservation(other, title_id)
        for loan_id in (returned_loan, overdue_loan, reserved_loan):
            with self.subTest(loan_id=loan_id):
                with self.assertRaises(AccountError):
                    load_renew_loan(loan_id, reader, "undergraduate")
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT loan_id, renewal_count, returned_at FROM loan WHERE reader_id = %s ORDER BY loan_id",
                (reader,),
            )
            rows = cursor.fetchall()
        self.assertEqual([row["renewal_count"] for row in rows], [0, 0, 0])
        self.assertIsNotNone(rows[0]["returned_at"])
        self.assertIsNone(rows[1]["returned_at"])
        self.assertIsNone(rows[2]["returned_at"])

    def test_dashboard_rereads_fee_and_reservation_changes(self):
        reader = self.add_user("a")
        title_id = self.add_title()
        copy_id = self.add_copy(title_id, "borrowed")
        loan_id = self.add_loan(reader, copy_id)
        self.add_waiting_reservation(reader, title_id)
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO fee (loan_id, amount, reason, status) VALUES (%s, 5.00, 'overdue', 'unpaid')",
                (loan_id,),
            )
            connection.commit()
        before = load_reader_dashboard(reader)
        self.assertEqual(int(before["summary"]["unpaid_count"]), 1)
        self.assertEqual(int(before["summary"]["waiting"]), 1)
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE fee SET status = 'paid' WHERE loan_id = %s", (loan_id,))
            cursor.execute(
                "UPDATE reservation SET status = 'cancelled' WHERE reader_id = %s AND title_id = %s",
                (reader, title_id),
            )
            connection.commit()
        after = load_reader_dashboard(reader)
        self.assertEqual(int(after["summary"]["unpaid_count"]), 0)
        self.assertEqual(int(after["summary"]["waiting"]), 0)

    def test_sql_comment_is_stored_as_text_and_the_review_table_remains(self):
        reader = self.add_user("a")
        title_id = self.add_title()
        payload = "'; DROP TABLE review; --"
        create_review(reader, title_id, 5, payload)
        rows = self.review_rows(title_id)
        self.assertEqual(rows[0]["comment"], payload)
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM review")
            self.assertGreaterEqual(int(cursor.fetchone()["n"]), 1)


def _ensure_schema(cfg, split_sql, root):
    name = cfg["database"].replace("`", "")
    admin = {key: value for key, value in cfg.items() if key != "database"}
    try:
        connection = pymysql.connect(**admin, database=name, charset="utf8mb4")
    except pymysql.err.OperationalError as exc:
        if exc.args[0] != 1049:
            raise
        connection = pymysql.connect(**admin, charset="utf8mb4")
        with connection.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        connection.commit()
        connection.close()
        connection = pymysql.connect(**admin, database=name, charset="utf8mb4")
    with connection.cursor() as cursor:
        cursor.execute("SHOW TABLES LIKE 'review'")
        if cursor.fetchone() is None:
            schema = (root / "database" / "01_schema.sql").read_text(encoding="utf-8")
            for statement in split_sql(schema):
                cursor.execute(statement)
        connection.commit()
    connection.close()

