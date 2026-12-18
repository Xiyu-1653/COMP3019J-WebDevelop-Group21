"""Request protection and transaction error handling without shared DB writes."""
import unittest
from unittest.mock import MagicMock, patch
from pymysql import OperationalError
from app import create_app
from app.services.circulation_transactions import transaction, DatabaseBusyError, DatabaseResultUnknownError


class TransactionTests(unittest.TestCase):
    def test_lock_errors_roll_back_once_without_automatic_retry(self):  # 锁超时或死锁时回滚一次，不自动重试。
        for code in (1205, 1213, 2013):
            with self.subTest(code=code):
                connect = MagicMock()
                connection = connect.return_value.__enter__.return_value
                expected = DatabaseBusyError if code in (1205, 1213) else DatabaseResultUnknownError
                with self.assertRaises(expected):
                    with transaction(connect):
                        raise OperationalError(code, 'private database details')
                connection.rollback.assert_called_once()
                connect.assert_called_once()
                connection.commit.assert_not_called()

    def test_commit_disconnect_is_not_replayed(self):  # 提交时断线，结果未知，不自动重复执行写操作。
        connect = MagicMock()
        connection = connect.return_value.__enter__.return_value
        connection.commit.side_effect = OperationalError(2013, 'connection lost')
        with self.assertRaises(DatabaseResultUnknownError):
            with transaction(connect) as (connection, cursor):
                cursor.execute('UPDATE copy SET status = %s', ('borrowed',))
                connection.commit()
        connection.commit.assert_called_once()
        cursor.execute.assert_called_once()


class DeskProtectionTests(unittest.TestCase):
    def setUp(self):
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY='test')
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=2, role='reader', username='alice', _account_csrf='token')

    def test_old_endpoints_reject_bad_csrf_without_loading_services(self):  # 防伪令牌无效时，借还路由应在加载服务前拒绝请求。
        with patch('app.blueprints.desk.load_circulation') as load, patch('app.blueprints.desk.generate_all_overdue_fees') as generate:
            for token in ('', 'wrong'):
                for path in ('/desk/borrow', '/desk/return'):
                    self.assertEqual(self.client.post(path, data={'csrf_token': token}).status_code, 400)
                with self.client.session_transaction() as session:
                    session['role'] = 'librarian'
                self.assertEqual(self.client.post('/desk/overdue/generate', data={'csrf_token': token}).status_code, 400)
            load.assert_not_called()
            generate.assert_not_called()

    def test_return_requires_a_specific_loan_id(self):  # 还书必须指明哪次借阅，不能只凭条码。
        service = MagicMock()
        with patch('app.blueprints.desk.load_circulation', return_value={'service': service}):
            for value in ('', 'bad', '0', '-1'):
                self.client.post('/desk/return', data={'csrf_token': 'token', 'barcode': 'KB-1', 'loan_id': value})
            service.return_copy.assert_not_called()
            self.client.post('/desk/return', data={'csrf_token': 'token', 'barcode': 'KB-1', 'loan_id': '10', 'reader_id': 999})
            service.return_copy.assert_called_once_with('KB-1', reader_id=2, loan_id=10)

    def test_busy_and_unknown_errors_have_different_safe_messages(self):  # 区分数据库忙和提交结果未知，后者需先刷新核对。
        for error, expected in [(DatabaseBusyError('Database busy; please retry.'), 'Database busy'),
                                (OperationalError(2013, 'SECRET_SQL_DETAILS'), 'Refresh your loans')]:
            with self.subTest(error=error):
                service = MagicMock()
                service.self_borrow.side_effect = error
                with patch('app.blueprints.desk.load_circulation', return_value={'service': service}):
                    self.client.post('/desk/borrow', data={'csrf_token': 'token', 'barcode': 'KB-1'})
                with self.client.session_transaction() as session:
                    message = session['_flashes'][-1][1]
                self.assertIn(expected, message)
                self.assertNotIn('SECRET_SQL_DETAILS', message)
