"""Opt-in MySQL workflow test. All fixture rows are removed in finally."""
import os
import unittest
from uuid import uuid4

from app.db import connect
from app.services import circulation_admin as admin, circulation_collection as collection, circulation_fees as fees, circulation_service as service


from tests.mysql_guard import activate_test_database, selected


@unittest.skipUnless(
    selected("RUN_CIRCULATION_DB_TESTS", "CIRCULATION_TEST_DATABASE_URL"),
    "Set RUN_CIRCULATION_DB_TESTS=1 and CIRCULATION_TEST_DATABASE_URL to a dedicated test database",
)
class CirculationWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._restore_database = activate_test_database(
            "RUN_CIRCULATION_DB_TESTS", "CIRCULATION_TEST_DATABASE_URL"
        )

    @classmethod
    def tearDownClass(cls):
        cls._restore_database()

    def test_return_payment_reservation_and_collection(self):  # 串联逾期归还、欠费拦截、确认付款、预约领取和馆员代借，核对各阶段状态。
        token = uuid4().hex[:16]
        users = []
        title_id = copy_id = None
        barcode = 'flow-' + token
        try:
            with connect() as connection, connection.cursor() as cursor:
                cursor.execute("INSERT INTO user (username, password_hash, role) VALUES (%s, 'test-only', 'librarian')", (token + 'staff',))
                librarian_id = cursor.lastrowid
                users.append(librarian_id)
                cursor.execute("INSERT INTO user (username, password_hash, role, reader_category) VALUES (%s, 'test-only', 'reader', 'undergraduate')", (token + 'reader',))
                reader_id = cursor.lastrowid
                users.append(reader_id)
                cursor.execute("INSERT INTO title (isbn, title, author, category) VALUES (%s, 'Workflow fixture', 'Test', 'Test')", (token,))
                title_id = cursor.lastrowid
                cursor.execute("INSERT INTO copy (title_id, barcode, status) VALUES (%s, %s, 'borrowed')", (title_id, barcode))
                copy_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO loan (reader_id, copy_id, librarian_id, borrowed_at, due_at) "
                    "VALUES (%s, %s, %s, DATE_SUB(NOW(), INTERVAL 2 DAY), DATE_SUB(NOW(), INTERVAL 1 DAY))",
                    (reader_id, copy_id, librarian_id),
                )
                connection.commit()
            service.return_copy(barcode, reader_id=reader_id)
            with connect() as connection, connection.cursor() as cursor:
                cursor.execute("SELECT f.fee_id FROM fee AS f JOIN loan AS l USING (loan_id) WHERE l.copy_id = %s", (copy_id,))
                fee_id = cursor.fetchone()['fee_id']
            with self.assertRaisesRegex(service.DeskError, 'unpaid'):
                service.self_borrow(reader_id, barcode)
            # Prepare an existing ready reservation, without implementing reservation creation.
            with connect() as connection, connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO reservation (reader_id, title_id, status, allocated_copy_id, collect_deadline) "
                    "VALUES (%s, %s, 'ready', %s, DATE_ADD(NOW(), INTERVAL 3 DAY))",
                    (reader_id, title_id, copy_id),
                )
                reservation_id = cursor.lastrowid
                cursor.execute("UPDATE copy SET status = 'reserved' WHERE copy_id = %s", (copy_id,))
                connection.commit()
            with self.assertRaisesRegex(service.DeskError, 'unpaid'):
                collection.collect(reservation_id, librarian_id)
            with connect() as connection, connection.cursor() as cursor:
                cursor.execute("SELECT status FROM reservation WHERE reservation_id = %s", (reservation_id,))
                self.assertEqual(cursor.fetchone()['status'], 'ready')
                cursor.execute("SELECT status FROM copy WHERE copy_id = %s", (copy_id,))
                self.assertEqual(cursor.fetchone()['status'], 'reserved')
            self.assertTrue(fees.record_payment(fee_id, librarian_id))
            self.assertFalse(fees.record_payment(fee_id, librarian_id))

            loan_id = collection.collect(reservation_id, librarian_id)
            with self.assertRaises(service.DeskError):
                collection.collect(reservation_id, librarian_id)
            with connect() as connection, connection.cursor() as cursor:
                cursor.execute("SELECT reader_id, librarian_id, TIMESTAMPDIFF(DAY, borrowed_at, due_at) AS days FROM loan WHERE loan_id = %s", (loan_id,))
                loan = cursor.fetchone()
                self.assertEqual(loan['reader_id'], reader_id)
                self.assertEqual(loan['librarian_id'], librarian_id)
                self.assertEqual(loan['days'], 14)
                cursor.execute("SELECT status FROM reservation WHERE reservation_id = %s", (reservation_id,))
                self.assertEqual(cursor.fetchone()['status'], 'fulfilled')
                cursor.execute("SELECT status FROM copy WHERE copy_id = %s", (copy_id,))
                self.assertEqual(cursor.fetchone()['status'], 'borrowed')
            service.return_copy(barcode, reader_id=reader_id)
            admin.borrow_for_reader(token + 'reader', barcode, librarian_id)
            records = admin.load_records(book_query=barcode, status='borrowed')
            self.assertEqual(len(records['loans']), 1)
            assisted_loan = records['loans'][0]
            self.assertEqual(assisted_loan['reader_id'], reader_id)
            from app.services.circulation_renewal import load_reader_loans
            active, history = load_reader_loans(reader_id)
            self.assertIn(assisted_loan['loan_id'], [loan['loan_id'] for loan in active])
            admin.return_loan(assisted_loan['loan_id'], librarian_id)
            active, history = load_reader_loans(reader_id)
            self.assertEqual(active, [])
            self.assertIn(assisted_loan['loan_id'], [loan['loan_id'] for loan in history])
            returned_records = admin.load_records(book_query=barcode, status='returned')
            self.assertEqual(returned_records['total_loans'], 3)
        finally:
            with connect() as connection, connection.cursor() as cursor:
                for user_id in users:
                    cursor.execute("DELETE FROM notification WHERE user_id = %s", (user_id,))
                if title_id is not None:
                    cursor.execute("DELETE FROM reservation WHERE title_id = %s", (title_id,))
                if copy_id is not None:
                    cursor.execute("DELETE FROM fee WHERE loan_id IN (SELECT loan_id FROM loan WHERE copy_id = %s)", (copy_id,))
                    cursor.execute("DELETE FROM loan WHERE copy_id = %s", (copy_id,))
                    cursor.execute("DELETE FROM copy WHERE copy_id = %s", (copy_id,))
                if title_id is not None:
                    cursor.execute("DELETE FROM title WHERE title_id = %s", (title_id,))
                for user_id in users:
                    cursor.execute("DELETE FROM user WHERE user_id = %s", (user_id,))
                connection.commit()
