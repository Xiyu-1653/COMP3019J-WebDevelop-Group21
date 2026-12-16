"""Opt-in concurrent and rollback tests using disposable MySQL fixtures."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4
from unittest.mock import patch
from app.db import connect
from app.services import circulation_service as service, circulation_renewal as renewal
from app.services.circulation_transactions import DatabaseBusyError


from tests.mysql_guard import activate_test_database, selected


@unittest.skipUnless(
    selected("RUN_CIRCULATION_DB_TESTS", "CIRCULATION_TEST_DATABASE_URL"),
    "Set RUN_CIRCULATION_DB_TESTS=1 and CIRCULATION_TEST_DATABASE_URL to a dedicated test database",
)
class CirculationRaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._restore_database = activate_test_database(
            "RUN_CIRCULATION_DB_TESTS", "CIRCULATION_TEST_DATABASE_URL"
        )

    @classmethod
    def tearDownClass(cls):
        cls._restore_database()

    def setUp(self):
        token = uuid4().hex[:16]
        self.title_ids = []
        self.copies = []
        self.reader_id = None
        self.extra_users = []
        self.addCleanup(self.clean_fixture)
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO user (username, password_hash, role, reader_category) VALUES (%s, 'test', 'reader', 'undergraduate')", ('race-' + token,))
            self.reader_id = cursor.lastrowid
            for number in range(6):
                cursor.execute("INSERT INTO title (isbn, title, author, category) VALUES (%s, 'Race fixture', 'Test', 'Test')", (token + str(number),))
                title_id = cursor.lastrowid
                self.title_ids.append(title_id)
                barcode = token + '-' + str(number)
                cursor.execute('INSERT INTO copy (title_id, barcode) VALUES (%s, %s)', (title_id, barcode))
                self.copies.append((cursor.lastrowid, barcode))
            connection.commit()

    def clean_fixture(self):
        with connect() as connection, connection.cursor() as cursor:
            if self.reader_id is not None:
                cursor.execute('DELETE FROM fee WHERE loan_id IN (SELECT loan_id FROM loan WHERE reader_id = %s)', (self.reader_id,))
                cursor.execute('DELETE FROM loan WHERE reader_id = %s', (self.reader_id,))
            for user_id in self.extra_users:
                cursor.execute('DELETE FROM fee WHERE loan_id IN (SELECT loan_id FROM loan WHERE reader_id = %s)', (user_id,))
                cursor.execute('DELETE FROM loan WHERE reader_id = %s', (user_id,))
                cursor.execute('DELETE FROM reservation WHERE reader_id = %s', (user_id,))
            for title_id in self.title_ids:
                cursor.execute('DELETE FROM notification WHERE reservation_id IN (SELECT reservation_id FROM reservation WHERE title_id = %s)', (title_id,))
                cursor.execute('DELETE FROM reservation WHERE title_id = %s', (title_id,))
                cursor.execute('DELETE FROM copy WHERE title_id = %s', (title_id,))
                cursor.execute('DELETE FROM title WHERE title_id = %s', (title_id,))
            if self.reader_id is not None:
                cursor.execute('DELETE FROM user WHERE user_id = %s', (self.reader_id,))
            for user_id in self.extra_users:
                cursor.execute('DELETE FROM user WHERE user_id = %s', (user_id,))
            connection.commit()

    def race(self, first, second):
        barrier = Barrier(2)
        def run(action):
            barrier.wait(timeout=10)
            try:
                action()
                return 'success'
            except (service.DeskError, renewal.AccountError):
                return 'rejected'
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, [first, second]))

    def active_loan(self, barcode):
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT l.loan_id, l.returned_at, l.renewal_count, c.status FROM loan AS l JOIN copy AS c USING (copy_id) WHERE c.barcode = %s ORDER BY l.loan_id DESC LIMIT 1', (barcode,))
            return cursor.fetchone()

    def test_same_reader_cannot_exceed_limit_with_simultaneous_checkouts(self):
        for copy_id, barcode in self.copies[:4]:
            service.self_borrow(self.reader_id, barcode)
        def borrow_fifth():
            service.self_borrow(self.reader_id, self.copies[4][1])
        def borrow_sixth():
            service.self_borrow(self.reader_id, self.copies[5][1])
        self.assertCountEqual(self.race(borrow_fifth, borrow_sixth), ['success', 'rejected'])
        current, history = renewal.load_reader_loans(self.reader_id)
        self.assertEqual(len(current), 5)

    def test_duplicate_return_and_stale_return_leave_new_loan_open(self):
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        old_id = self.active_loan(barcode)['loan_id']
        def return_old():
            service.return_copy(barcode, reader_id=self.reader_id, loan_id=old_id)
        self.assertCountEqual(self.race(return_old, return_old), ['success', 'rejected'])
        service.self_borrow(self.reader_id, barcode)
        new_id = self.active_loan(barcode)['loan_id']
        with self.assertRaises(service.DeskError):
            return_old()
        saved = self.active_loan(barcode)
        self.assertEqual(saved['loan_id'], new_id)
        self.assertIsNone(saved['returned_at'])
        self.assertEqual(saved['status'], 'borrowed')

    def test_renew_and_return_finish_with_one_closed_loan(self):
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        loan_id = self.active_loan(barcode)['loan_id']
        def renew():
            renewal.load_renew_loan(loan_id, self.reader_id, 'undergraduate')
        def return_book():
            service.return_copy(barcode, reader_id=self.reader_id, loan_id=loan_id)
        results = self.race(renew, return_book)
        saved = self.active_loan(barcode)
        self.assertIsNotNone(saved['returned_at'])
        self.assertEqual(saved['status'], 'available')
        self.assertIn(saved['renewal_count'], (0, 1))
        self.assertEqual(results.count('success'), 1 + saved['renewal_count'])

    def test_fee_failure_rolls_back_return_and_copy_update(self):
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        loan_id = self.active_loan(barcode)['loan_id']
        with patch.object(service, 'generate_overdue_fees', side_effect=RuntimeError('test failure')):
            with self.assertRaises(RuntimeError):
                service.return_copy(barcode, reader_id=self.reader_id, loan_id=loan_id)
        saved = self.active_loan(barcode)
        self.assertIsNone(saved['returned_at'])
        self.assertEqual(saved['status'], 'borrowed')

    def test_real_lock_timeout_rolls_back_and_can_be_retried(self):
        copy_id, barcode = self.copies[0]
        def short_timeout_connection():
            connection = connect()
            with connection.cursor() as cursor:
                cursor.execute('SET SESSION innodb_lock_wait_timeout = 1')
            return connection
        with connect() as blocker, blocker.cursor() as cursor:
            cursor.execute('SELECT copy_id FROM copy WHERE copy_id = %s FOR UPDATE', (copy_id,))
            with patch.object(service, 'connect', side_effect=short_timeout_connection):
                with self.assertRaises(DatabaseBusyError):
                    service.self_borrow(self.reader_id, barcode)
            blocker.rollback()
        self.assertIsNone(self.active_loan(barcode))
        service.self_borrow(self.reader_id, barcode)
        self.assertIsNotNone(self.active_loan(barcode))

    def test_graduation_limits_and_return(self):
        from app.services.account_summary import load_reader_dashboard

        def set_date(days, category):
            with connect() as db, db.cursor() as cur:
                cur.execute("UPDATE user SET graduation_date = CURDATE() + INTERVAL %s DAY, "
                            "reader_category = %s WHERE user_id = %s", (days, category, self.reader_id))
                db.commit()

        first, second = [copy[1] for copy in self.copies[:2]]
        set_date(15, 'undergraduate')
        summary = load_reader_dashboard(self.reader_id)['summary']
        self.assertEqual(summary['graduation_days'], 15)
        self.assertEqual(summary['on_loan'], 0)
        service.self_borrow(self.reader_id, first)
        loan_id = self.active_loan(first)['loan_id']
        renewal.load_renew_loan(loan_id, self.reader_id, 'undergraduate')
        set_date(15, 'postgraduate')
        service.self_borrow(self.reader_id, second)
        current, _ = renewal.load_reader_loans(self.reader_id)
        self.assertEqual(len(current), 2)
        for loan in current:
            self.assertEqual(loan['due_at'], summary['graduation_deadline'])
            self.assertFalse(loan['can_renew'])
        second_id = self.active_loan(second)['loan_id']
        with self.assertRaisesRegex(renewal.AccountError, 'graduation deadline'):
            renewal.load_renew_loan(second_id, self.reader_id, 'postgraduate')
        for days in (14, 0, -1):
            set_date(days, 'postgraduate')
            with self.assertRaisesRegex(service.DeskError, 'graduation'):
                service.self_borrow(self.reader_id, self.copies[2][1])
            with self.assertRaisesRegex(renewal.AccountError, 'graduation'):
                renewal.load_renew_loan(second_id, self.reader_id, 'postgraduate')
        service.return_copy(first, reader_id=self.reader_id, loan_id=loan_id)
        self.assertIsNotNone(self.active_loan(first)['returned_at'])
        set_date(-1, 'teaching_staff')
        service.self_borrow(self.reader_id, self.copies[2][1])

    def test_exact_deadline_allows_borrow_and_renew_and_has_no_late_fee(self):
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        loan_id = self.active_loan(barcode)['loan_id']
        fixed_time = 1800000000
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute('UPDATE loan SET due_at = FROM_UNIXTIME(%s) WHERE loan_id = %s', (fixed_time, loan_id))
            connection.commit()

        def fixed_time_connection():
            connection = connect()
            with connection.cursor() as cursor:
                cursor.execute('SET timestamp = %s', (fixed_time,))
            return connection

        with patch.object(service, 'connect', side_effect=fixed_time_connection), patch.object(renewal, 'connect', side_effect=fixed_time_connection):
            service.self_borrow(self.reader_id, self.copies[1][1])
            self.assertEqual(renewal.load_renew_loan(loan_id, self.reader_id, 'undergraduate'), 14)
            with connect() as connection, connection.cursor() as cursor:
                cursor.execute('UPDATE loan SET due_at = FROM_UNIXTIME(%s) WHERE loan_id = %s', (fixed_time, loan_id))
                connection.commit()
            service.return_copy(barcode, reader_id=self.reader_id, loan_id=loan_id)
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) AS n FROM fee WHERE loan_id = %s', (loan_id,))
            self.assertEqual(cursor.fetchone()['n'], 0)

    def test_two_simultaneous_renewals_extend_the_loan_once(self):
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        loan_id = self.active_loan(barcode)['loan_id']

        def renew():
            renewal.load_renew_loan(loan_id, self.reader_id, 'undergraduate')

        self.assertCountEqual(self.race(renew, renew), ['success', 'rejected'])
        saved = self.active_loan(barcode)
        self.assertEqual(saved['renewal_count'], 1)
        self.assertIsNone(saved['returned_at'])

    def test_borrow_and_inventory_status_update_leave_a_consistent_copy(self):
        copy_id, barcode = self.copies[0]

        def borrow():
            service.self_borrow(self.reader_id, barcode)

        def mark_lost():
            from app.services.catalogue_queries import CatalogueError, update_copy_status
            try:
                with connect() as connection, connection.cursor() as cursor:
                    update_copy_status(cursor, copy_id, 'lost')
                    connection.commit()
            except CatalogueError as exc:
                raise service.DeskError(str(exc)) from exc

        results = self.race(borrow, mark_lost)
        self.assertEqual(sorted(results), ['rejected', 'success'])
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.status, COUNT(l.loan_id) AS open_loans "
                "FROM copy AS c LEFT JOIN loan AS l ON l.copy_id = c.copy_id AND l.returned_at IS NULL "
                "WHERE c.copy_id = %s GROUP BY c.status",
                (copy_id,),
            )
            saved = cursor.fetchone()
        if saved['status'] == 'borrowed':
            self.assertEqual(saved['open_loans'], 1)
        else:
            self.assertEqual(saved['status'], 'lost')
            self.assertEqual(saved['open_loans'], 0)

    def test_return_and_another_readers_borrow_leave_one_open_loan(self):
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        loan_id = self.active_loan(barcode)['loan_id']
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO user (username, password_hash, role, reader_category) "
                "VALUES (%s, 'test', 'reader', 'undergraduate')",
                ('other-' + uuid4().hex[:12],),
            )
            other = cursor.lastrowid
            connection.commit()
        self.extra_users.append(other)

        def give_back():
            service.return_copy(barcode, reader_id=self.reader_id, loan_id=loan_id)

        def borrow_other():
            service.self_borrow(other, barcode)

        self.race(give_back, borrow_other)
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.status, COUNT(l.loan_id) AS open_loans "
                "FROM copy AS c LEFT JOIN loan AS l ON l.copy_id = c.copy_id AND l.returned_at IS NULL "
                "WHERE c.barcode = %s GROUP BY c.status",
                (barcode,),
            )
            saved = cursor.fetchone()
        self.assertIn(saved['status'], ('available', 'borrowed'))
        self.assertEqual(saved['open_loans'], 1 if saved['status'] == 'borrowed' else 0)

    def test_two_librarians_cannot_pay_the_same_fee_twice(self):
        from app.services.circulation_fees import record_payment
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        loan_id = self.active_loan(barcode)['loan_id']
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO user (username, password_hash, role) VALUES (%s, 'test', 'librarian')",
                ('pay-' + uuid4().hex[:12],),
            )
            librarian = cursor.lastrowid
            cursor.execute(
                "INSERT INTO fee (loan_id, amount, reason, status) VALUES (%s, 5.00, 'overdue', 'unpaid')",
                (loan_id,),
            )
            fee_id = cursor.lastrowid
            connection.commit()
        self.extra_users.append(librarian)

        def pay():
            return record_payment(fee_id, librarian)

        barrier = Barrier(2)

        def run(action):
            barrier.wait(timeout=10)
            try:
                return action()
            except Exception as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, [pay, pay]))
        self.assertCountEqual(results, [True, False])
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT status, amount, COUNT(*) AS n FROM fee WHERE fee_id = %s", (fee_id,))
            saved = cursor.fetchone()
        self.assertEqual(saved['status'], 'paid')
        self.assertEqual(saved['n'], 1)

    def test_two_overdue_generations_leave_one_charge(self):
        from app.services.circulation_fees import generate_all_overdue_fees
        barcode = self.copies[0][1]
        service.self_borrow(self.reader_id, barcode)
        loan_id = self.active_loan(barcode)['loan_id']
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE loan SET due_at = DATE_SUB(NOW(), INTERVAL 1 DAY) WHERE loan_id = %s", (loan_id,))
            connection.commit()
        self.assertCountEqual(self.race(generate_all_overdue_fees, generate_all_overdue_fees), ['success', 'success'])
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS n, SUM(amount) AS total FROM fee WHERE loan_id = %s AND reason = 'overdue'",
                (loan_id,),
            )
            saved = cursor.fetchone()
        self.assertEqual(saved['n'], 1)
        self.assertEqual(int(saved['total']), 5)
