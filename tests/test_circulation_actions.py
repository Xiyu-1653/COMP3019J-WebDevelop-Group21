"""Checkout and offline-payment regression tests; shared database access is blocked."""
import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from app.services import circulation_collection as collection, circulation_fees as fees, circulation_service as service


class CollectionTests(unittest.TestCase):
    def test_collection_applies_category_rules_and_rejects_ineligible_readers(self):  # 预约领取也要按类别计算借期，不符合资格时不能写入借阅或完成预约。
        for category, days, limit in [('undergraduate', 14, 5), ('postgraduate', 30, 10), ('teaching_staff', 60, 10)]:
            for reason in ['success', 'overdue', 'unpaid', 'limit']:
                with self.subTest(category=category, reason=reason):
                    cursor = MagicMock()
                    cursor.lastrowid = 42
                    cursor.fetchone.side_effect = [
                        {'user_id': 9}, {'reader_id': 2, 'allocated_copy_id': 4},
                        {'copy_id': 4, 'title_id': 100, 'status': 'reserved'},
                        {'reader_category': category},
                        {'exists': 1} if reason == 'unpaid' else None,
                    ]
                    loans = []
                    if reason == 'overdue':
                        loans = [{'title_id': 1, 'overdue': 1}]
                    if reason == 'limit':
                        loans = [{'title_id': title, 'overdue': 0} for title in range(limit)]
                    cursor.fetchall.return_value = loans
                    if reason == 'success':
                        self.assertEqual(collection.collect_with_cursor(cursor, 7, 9), 42)
                        inserts = [call for call in cursor.execute.call_args_list if 'INSERT INTO loan' in call.args[0]]
                        self.assertEqual(inserts[0].args[1], (2, 4, 9, days))
                        self.assertIn("status = 'fulfilled'", cursor.execute.call_args.args[0])
                    else:
                        with self.assertRaises(service.DeskError):
                            collection.collect_with_cursor(cursor, 7, 9)
                        sql = ' '.join(call.args[0] for call in cursor.execute.call_args_list)
                        self.assertNotIn('INSERT INTO loan', sql)
                        self.assertNotIn('UPDATE reservation', sql)

    def test_missing_expired_or_collected_reservation_is_rejected(self):  # 只能领取仍有效的待取预约，截止时间必须晚于当前时间。
        cursor = MagicMock()
        cursor.fetchone.side_effect = [{'user_id': 9}, None]
        with self.assertRaisesRegex(service.DeskError, 'no longer ready'):
            collection.collect_with_cursor(cursor, 7, 9)
        self.assertIn('collect_deadline > NOW()', cursor.execute.call_args.args[0])

    def test_collection_failure_does_not_commit(self):  # 领取失败不提交事务。
        with patch.object(collection, 'connect') as connect, patch.object(
            collection, 'collect_with_cursor', side_effect=service.DeskError('blocked')
        ):
            with self.assertRaises(service.DeskError):
                collection.collect(7, 9)
            connect.return_value.__enter__.return_value.commit.assert_not_called()


class FeePaymentTests(unittest.TestCase):
    def test_payment_preserves_paid_and_cancelled_records(self):  # 只更新未付款项，已付不重复处理，已取消的记录不能确认收款。
        for status in ['unpaid', 'paid', 'cancelled', None]:
            with self.subTest(status=status), patch.object(fees, 'connect') as connect:
                connection = connect.return_value.__enter__.return_value
                cursor = connection.cursor.return_value.__enter__.return_value
                fee = None if status is None else {'status': status}
                cursor.fetchone.side_effect = [{'user_id': 9}, fee]
                if status in ['cancelled', None]:
                    with self.assertRaises(fees.FeePaymentError):
                        fees.record_payment(1, 9)
                    connection.commit.assert_not_called()
                elif status == 'paid':
                    self.assertFalse(fees.record_payment(1, 9))
                    connection.commit.assert_not_called()
                else:
                    self.assertTrue(fees.record_payment(1, 9))
                    connection.commit.assert_called_once()
                updates = [call for call in cursor.execute.call_args_list if 'UPDATE fee' in call.args[0]]
                self.assertEqual(len(updates), 1 if status == 'unpaid' else 0)

    def test_service_rejects_invalid_librarian(self):  # 无有效馆员身份时拒绝确认付款。
        with patch.object(fees, 'connect') as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = None
            with self.assertRaises(fees.FeePaymentError):
                fees.record_payment(1, 2)


class CirculationActionRoutes(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY='test')
        self.client = self.app.test_client()
        guard = patch('pymysql.connect', side_effect=AssertionError('No shared DB in route tests'))
        guard.start()
        self.addCleanup(guard.stop)

    def sign_in(self, role='librarian'):
        with self.client.session_transaction() as session:
            session.update(user_id=9, role=role, username='test', _account_csrf='token')

    def test_collection_ignores_forged_staff_identity_and_period(self):  # 领取时忽略表单伪造的馆员和借期，使用会话身份与后端规则。
        self.sign_in()
        with patch('app.services.circulation_collection.collect') as collect:
            response = self.client.post('/desk/collect', data={
                'csrf_token': 'token', 'reservation_id': '7', 'librarian_id': '999', 'loan_days': '999',
            })
        self.assertEqual(response.status_code, 302)
        collect.assert_called_once_with(7, 9)

    def test_new_actions_reject_missing_csrf_before_service(self):  # 缺少防伪令牌时返回 400，不调用领取或付款服务。
        self.sign_in()
        with patch('app.services.circulation_collection.collect') as collect, patch('app.services.circulation_fees.record_payment') as pay:
            self.assertEqual(self.client.post('/desk/collect', data={'reservation_id': 7}).status_code, 400)
            self.assertEqual(self.client.post('/fees/1/pay').status_code, 400)
        collect.assert_not_called()
        pay.assert_not_called()

    def test_reader_cannot_confirm_collection_or_payment(self):  # 普通读者无权代为确认领取或付款。
        self.sign_in('reader')
        with patch('app.services.circulation_collection.collect') as collect, patch('app.services.circulation_fees.record_payment') as pay:
            for path in ['/desk/collect', '/fees/1/pay']:
                self.assertEqual(self.client.post(path, data={'csrf_token': 'token'}).status_code, 302)
        collect.assert_not_called()
        pay.assert_not_called()

    def test_payment_route_uses_session_staff_identity(self):  # 确认付款时从会话获取馆员 ID。
        self.sign_in()
        with patch('app.services.circulation_fees.record_payment', return_value=True) as pay:
            response = self.client.post('/fees/1/pay', data={'csrf_token': 'token', 'librarian_id': 999})
        self.assertEqual(response.status_code, 302)
        pay.assert_called_once_with(1, 9)

    def test_fee_page_renders_payment_form(self):  # 检查费用页是否渲染确认付款表单。
        self.sign_in()
        loan = {'loan_id': 1, 'username': 'alice', 'title': 'Book', 'barcode': 'KB-1',
                'due_at': 'yesterday', 'returned_at': None, 'amount': 5,
                'fee_status': 'unpaid', 'fee_id': 3}
        with patch('app.blueprints.desk.load_overdue_loans', return_value=[loan]):
            response = self.client.get('/desk/overdue')
        self.assertIn(b'/fees/3/pay', response.data)
