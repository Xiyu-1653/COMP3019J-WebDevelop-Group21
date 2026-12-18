"""Real MySQL races for reservations. Skipped without a dedicated test database.

Set both:

    RUN_CIRCULATION_DB_TESTS=1
    CIRCULATION_TEST_DATABASE_URL=mysql+pymysql://USER:PASSWORD@HOST:3306/knowbook_circulation_test
"""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pymysql

from app.db import connect
from app.services.reservation_allocation import allocate_available_copy
from app.services.reservation_collection import cancel_reservation
from app.services.reservation_expiration import process_expired_reservations
from app.services.reservation_queue import create_reservation
from tests.mysql_guard import activate_test_database, selected


# 让多个线程在同一时刻一起执行动作（用 Barrier 对齐起跑），谁报错就把错误本身当结果返回。
def _race(actions):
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
    selected("RUN_CIRCULATION_DB_TESTS", "CIRCULATION_TEST_DATABASE_URL"),
    "Set RUN_CIRCULATION_DB_TESTS=1 and CIRCULATION_TEST_DATABASE_URL to a dedicated test database",
)
# 预约并发测试：用真实 MySQL 同时执行操作，验证锁和约束能防止重复/冲突（需要单独的测试数据库）。
class ReservationConcurrencyTests(unittest.TestCase):
    # 整个测试类开始前：把环境切到专门的测试数据库。
    @classmethod
    def setUpClass(cls):
        cls._restore_database = activate_test_database(
            "RUN_CIRCULATION_DB_TESTS", "CIRCULATION_TEST_DATABASE_URL"
        )

    # 整个测试类结束后：恢复原来的数据库环境。
    @classmethod
    def tearDownClass(cls):
        cls._restore_database()

    # 每个测试开始前：生成随机标记，记录这次创建的测试用户和书，方便结束后清理。
    def setUp(self):
        self.token = uuid4().hex[:12]
        self.users = []
        self.titles = []
        self.addCleanup(self.cleanup)

    # 每个测试结束后：把这次测试插入的用户、副本、书、预约、借阅、费用、通知全部删掉。
    def cleanup(self):
        with connect() as connection, connection.cursor() as cursor:
            for user_id in self.users:
                cursor.execute("DELETE FROM notification WHERE user_id = %s", (user_id,))
                cursor.execute(
                    "DELETE FROM fee WHERE loan_id IN (SELECT loan_id FROM loan WHERE reader_id = %s)",
                    (user_id,),
                )
                cursor.execute("DELETE FROM loan WHERE reader_id = %s", (user_id,))
                cursor.execute("DELETE FROM reservation WHERE reader_id = %s", (user_id,))
            for title_id in self.titles:
                cursor.execute("DELETE FROM copy WHERE title_id = %s", (title_id,))
                cursor.execute("DELETE FROM title WHERE title_id = %s", (title_id,))
            for user_id in self.users:
                cursor.execute("DELETE FROM user WHERE user_id = %s", (user_id,))
            connection.commit()

    # 往数据库插一个测试用户（默认读者，也可指定 librarian），返回用户编号。
    def add_user(self, role="reader"):
        name = f"{self.token}-{role[0]}-{len(self.users)}"
        category = "undergraduate" if role == "reader" else None
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO user (username, password_hash, role, reader_category) VALUES (%s, 'test', %s, %s)",
                (name, role, category),
            )
            user_id = cursor.lastrowid
            connection.commit()
        self.users.append(user_id)
        return user_id

    # 往数据库插一本测试书和指定数量的副本（默认 1 本可借），返回书名编号和副本编号列表。
    def add_title(self, copies=1, status="available"):
        isbn = f"{self.token}{len(self.titles)}"[:20]
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO title (isbn, title, author, category) VALUES (%s, %s, 'Test', 'Test')",
                (isbn, f"Reservation {self.token}"),
            )
            title_id = cursor.lastrowid
            ids = []
            for number in range(copies):
                cursor.execute(
                    "INSERT INTO copy (title_id, barcode, status) VALUES (%s, %s, %s)",
                    (title_id, f"{self.token}-{len(self.titles)}-{number}", status),
                )
                ids.append(cursor.lastrowid)
            connection.commit()
        self.titles.append(title_id)
        return title_id, ids

    # 模拟一次预约操作：创建预约，有可借副本就尝试分配，最后一起提交；遇到唯一约束冲突就回滚。
    def reserve(self, reader_id, title_id):
        with connect() as connection, connection.cursor() as cursor:
            try:
                reservation_id = create_reservation(cursor, reader_id, title_id)
                cursor.execute(
                    "SELECT copy_id FROM copy WHERE title_id = %s AND status = 'available' "
                    "ORDER BY copy_id LIMIT 1",
                    (title_id,),
                )
                copy = cursor.fetchone()
                if copy is not None:
                    allocate_available_copy(cursor, copy["copy_id"])
                connection.commit()
                return reservation_id
            except pymysql.err.IntegrityError:
                connection.rollback()
                raise

    # 查出这本书当前的预约、副本列表和未归还的借阅数量，用来检查并发操作后的结果。
    def rows(self, title_id):
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT reservation_id, reader_id, status, allocated_copy_id "
                "FROM reservation WHERE title_id = %s ORDER BY reservation_id",
                (title_id,),
            )
            reservations = cursor.fetchall()
            cursor.execute("SELECT copy_id, status FROM copy WHERE title_id = %s", (title_id,))
            copies = cursor.fetchall()
            cursor.execute(
                "SELECT COUNT(*) AS n FROM loan WHERE copy_id IN "
                "(SELECT copy_id FROM copy WHERE title_id = %s) AND returned_at IS NULL",
                (title_id,),
            )
            loans = cursor.fetchone()["n"]
        return reservations, copies, loans

    # 同一个读者同时对同一本书点两次预约：只能成功一次（靠数据库唯一约束拦住）。
    def test_same_reader_cannot_open_two_reservations_for_one_title(self):
        reader = self.add_user()
        title_id, _copies = self.add_title()

        def once():
            return self.reserve(reader, title_id)

        results = _race([once, once])
        successes = [item for item in results if isinstance(item, int)]
        failures = [item for item in results if isinstance(item, Exception)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        reservations, copies, loans = self.rows(title_id)
        open_rows = [row for row in reservations if row["status"] in ("waiting", "ready")]
        self.assertEqual(len(open_rows), 1)
        self.assertEqual(loans, 0)
        ready = [row for row in open_rows if row["status"] == "ready"]
        self.assertLessEqual(len(ready), 1)
        if ready:
            self.assertEqual(copies[0]["status"], "reserved")

    # 两个读者同时预约只有一本可借副本的书：只有一个能拿到 ready，另一个保持排队。
    def test_two_readers_cannot_be_allocated_the_same_copy(self):
        first = self.add_user()
        second = self.add_user()
        title_id, copy_ids = self.add_title()
        results = _race([
            lambda: self.reserve(first, title_id),
            lambda: self.reserve(second, title_id),
        ])
        self.assertTrue(all(isinstance(item, int) for item in results))
        reservations, copies, loans = self.rows(title_id)
        ready = [row for row in reservations if row["status"] == "ready"]
        waiting = [row for row in reservations if row["status"] == "waiting"]
        self.assertEqual(len(ready), 1)
        self.assertEqual(len(waiting), 1)
        self.assertEqual(ready[0]["allocated_copy_id"], copy_ids[0])
        self.assertIsNone(waiting[0]["allocated_copy_id"])
        self.assertEqual(copies[0]["status"], "reserved")
        self.assertEqual(loans, 0)
        self.assertLessEqual(ready[0]["reservation_id"], waiting[0]["reservation_id"])

    # 读者取消预约和馆员确认领取同时进行：只能成功一个，数据保持一致。
    def test_cancel_and_collect_cannot_both_succeed(self):
        from app.services.circulation_collection import collect_with_cursor
        from app.services.circulation_service import DeskError
        from app.services.reservation_collection import ReservationError

        reader = self.add_user()
        librarian = self.add_user("librarian")
        title_id, copy_ids = self.add_title(status="reserved")
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO reservation (reader_id, title_id, status, allocated_copy_id, collect_deadline) "
                "VALUES (%s, %s, 'ready', %s, DATE_ADD(NOW(), INTERVAL 2 DAY))",
                (reader, title_id, copy_ids[0]),
            )
            reservation_id = cursor.lastrowid
            connection.commit()

        def cancel():
            with connect() as connection, connection.cursor() as cursor:
                cancel_reservation(cursor, reservation_id, reader)
                connection.commit()

        def collect():
            with connect() as connection, connection.cursor() as cursor:
                try:
                    collect_with_cursor(cursor, reservation_id, librarian)
                    connection.commit()
                except DeskError:
                    connection.rollback()
                    raise

        results = _race([cancel, collect])
        successes = [item for item in results if not isinstance(item, Exception)]
        self.assertEqual(len(successes), 1)
        reservations, copies, loans = self.rows(title_id)
        status = reservations[0]["status"]
        self.assertIn(status, ("cancelled", "fulfilled"))
        if status == "fulfilled":
            self.assertEqual(loans, 1)
            self.assertEqual(copies[0]["status"], "borrowed")
        else:
            self.assertEqual(loans, 0)
            self.assertIn(copies[0]["status"], ("available", "reserved"))
        self.assertTrue(any(isinstance(item, (DeskError, ReservationError)) for item in results))

    # 刚到截止时间同时触发过期处理和领取：过期胜出，预约变 expired、副本可借、只发一条过期通知。
    def test_deadline_equality_expires_and_cannot_also_be_collected(self):
        from app.services.circulation_collection import collect_with_cursor

        reader = self.add_user()
        librarian = self.add_user("librarian")
        title_id, copy_ids = self.add_title(status="reserved")
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO reservation (reader_id, title_id, status, allocated_copy_id, collect_deadline) "
                "VALUES (%s, %s, 'ready', %s, NOW())",
                (reader, title_id, copy_ids[0]),
            )
            reservation_id = cursor.lastrowid
            connection.commit()

        def expire():
            with connect() as connection, connection.cursor() as cursor:
                count = process_expired_reservations(cursor)
                connection.commit()
                return count

        def collect():
            with connect() as connection, connection.cursor() as cursor:
                collect_with_cursor(cursor, reservation_id, librarian)
                connection.commit()

        _race([expire, collect])
        reservations, copies, loans = self.rows(title_id)
        self.assertEqual(reservations[0]["status"], "expired")
        self.assertEqual(loans, 0)
        self.assertEqual(copies[0]["status"], "available")
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS n FROM notification WHERE reservation_id = %s "
                "AND message LIKE 'Your reservation has expired%%'",
                (reservation_id,),
            )
            self.assertEqual(cursor.fetchone()["n"], 1)

    # 两次过期处理同时跑：不重复发通知，副本只传给一个下一位。
    def test_two_expiration_passes_do_not_duplicate_notifications_or_copies(self):
        holder = self.add_user()
        waiter = self.add_user()
        title_id, copy_ids = self.add_title(status="reserved")
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO reservation (reader_id, title_id, status, allocated_copy_id, collect_deadline) "
                "VALUES (%s, %s, 'ready', %s, DATE_SUB(NOW(), INTERVAL 1 MINUTE))",
                (holder, title_id, copy_ids[0]),
            )
            cursor.execute(
                "INSERT INTO reservation (reader_id, title_id) VALUES (%s, %s)",
                (waiter, title_id),
            )
            connection.commit()

        def expire():
            with connect() as connection, connection.cursor() as cursor:
                process_expired_reservations(cursor)
                connection.commit()

        _race([expire, expire])
        reservations, copies, _loans = self.rows(title_id)
        by_reader = {row["reader_id"]: row for row in reservations}
        self.assertEqual(by_reader[holder]["status"], "expired")
        self.assertEqual(by_reader[waiter]["status"], "ready")
        self.assertEqual(by_reader[waiter]["allocated_copy_id"], copy_ids[0])
        self.assertEqual(copies[0]["status"], "reserved")
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT message, COUNT(*) AS n FROM notification WHERE user_id IN (%s, %s) GROUP BY message",
                (holder, waiter),
            )
            counts = {row["message"]: row["n"] for row in cursor.fetchall()}
        self.assertEqual(sum(counts.values()), 2)

    # 两个馆员同时确认领取同一条待领取预约：只有一个成功，只产生一条借阅记录。
    def test_two_librarians_cannot_collect_one_ready_reservation(self):
        from app.services.circulation_collection import collect

        reader = self.add_user()
        first = self.add_user("librarian")
        second = self.add_user("librarian")
        title_id, copy_ids = self.add_title(status="reserved")
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO reservation (reader_id, title_id, status, allocated_copy_id, collect_deadline) "
                "VALUES (%s, %s, 'ready', %s, DATE_ADD(NOW(), INTERVAL 2 DAY))",
                (reader, title_id, copy_ids[0]),
            )
            reservation_id = cursor.lastrowid
            connection.commit()
        results = _race([
            lambda: collect(reservation_id, first),
            lambda: collect(reservation_id, second),
        ])
        successes = [item for item in results if isinstance(item, int)]
        self.assertEqual(len(successes), 1)
        reservations, copies, loans = self.rows(title_id)
        self.assertEqual(reservations[0]["status"], "fulfilled")
        self.assertEqual(copies[0]["status"], "borrowed")
        self.assertEqual(loans, 1)

    # 还书和另一个读者同时预约同一本书：副本最终状态和预约状态要一致（不会出现借出又有 ready 预约等矛盾）。
    def test_return_and_new_reservation_keep_one_copy_state(self):
        from app.services import circulation_service as service

        holder = self.add_user()
        other = self.add_user()
        title_id, copy_ids = self.add_title()
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT barcode FROM copy WHERE copy_id = %s", (copy_ids[0],))
            barcode = cursor.fetchone()["barcode"]
        service.self_borrow(holder, barcode)
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT loan_id FROM loan WHERE copy_id = %s AND returned_at IS NULL",
                (copy_ids[0],),
            )
            loan_id = cursor.fetchone()["loan_id"]

        def give_back():
            service.return_copy(barcode, reader_id=holder, loan_id=loan_id)

        def reserve():
            return self.reserve(other, title_id)

        _race([give_back, reserve])
        reservations, copies, loans = self.rows(title_id)
        self.assertEqual(len(copies), 1)
        self.assertIn(copies[0]["status"], ("available", "reserved", "borrowed"))
        if copies[0]["status"] == "borrowed":
            self.assertEqual(loans, 1)
        else:
            self.assertEqual(loans, 0)
        ready = [row for row in reservations if row["status"] == "ready"]
        if copies[0]["status"] == "reserved":
            self.assertEqual(len(ready), 1)
        if copies[0]["status"] == "available":
            self.assertEqual(ready, [])
