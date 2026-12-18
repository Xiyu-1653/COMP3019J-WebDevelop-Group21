import unittest
from unittest.mock import MagicMock, patch
from app import create_app
from app.services import circulation_admin as admin, circulation_service as service


class AdminDeskTests(unittest.TestCase):
    def test_records_default_query_includes_all_readers_and_paginates(self):  # 馆员默认查看所有读者的借阅记录，按页返回。
        with patch.object(admin, 'connect') as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = {'total': 21}
            cursor.fetchall.return_value = []
            context = admin.load_records(page=99)
        self.assertEqual(context['page'], 2)
        self.assertEqual(context['total_pages'], 2)
        count, rows = cursor.execute.call_args_list
        self.assertNotIn('WHERE', count.args[0])
        self.assertEqual(rows.args[1], (20, 20))
        self.assertIn("WHEN l.returned_at IS NOT NULL THEN 'returned'", rows.args[0])

    def test_filters_are_parameterized_and_wildcards_are_literal(self):  # 筛选值用参数传入，通配符按普通字符匹配。
        with patch.object(admin, 'connect') as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = {'total': 0}
            cursor.fetchall.return_value = []
            admin.load_records('a%', 'book_', 'overdue')
        parameters = cursor.execute.call_args.args[1]
        self.assertEqual(parameters, ('%a!%%', 'a%', '%book!_%', 'book_', 'overdue', 20, 0))

    def test_assisted_checkout_resolves_exact_username_or_numeric_id(self):  # 代借时通过精确用户名或数字 ID 查找读者。
        for identifier, results in [('alice', [{'user_id': 2}]), ('2', [None, {'user_id': 2}])]:
            with self.subTest(identifier=identifier), patch.object(admin, 'connect') as connect, patch.object(service, 'borrow') as borrow:
                cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                cursor.fetchone.side_effect = results
                admin.borrow_for_reader(identifier, ' KB-1 ', 9)
                borrow.assert_called_once_with(2, 'KB-1', 9)

    def test_unknown_reader_does_not_borrow(self):  # 找不到读者时不调用借阅服务。
        with patch.object(admin, 'connect') as connect, patch.object(service, 'borrow') as borrow:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = None
            with self.assertRaises(service.DeskError):
                admin.borrow_for_reader('missing', 'KB-1', 9)
            borrow.assert_not_called()

    def test_stale_return_cannot_close_a_new_loan(self):  # 拦截过时的归还请求，避免误关新借阅。
        with patch.object(service, 'connect') as connect, patch.object(service, '_lock_copy', return_value={'copy_id': 1}), patch.object(service, '_close_loan') as close:
            connection = connect.return_value.__enter__.return_value
            cursor = connection.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = {'loan_id': 20}
            with self.assertRaisesRegex(service.DeskError, 'already been returned'):
                service.return_copy('KB-1', loan_id=10)
            close.assert_not_called()
            connection.commit.assert_not_called()

    def test_assisted_return_binds_original_loan(self):  # 馆员代还时传入原始借阅 ID。
        with patch.object(admin, 'connect') as connect, patch.object(service, 'return_copy') as return_copy:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.side_effect = [{'user_id': 9}, {'barcode': 'KB-1'}]
            admin.return_loan(10, 9)
        return_copy.assert_called_once_with('KB-1', loan_id=10)


class AdminDeskRoutes(unittest.TestCase):
    def setUp(self):
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY='test')
        self.client = app.test_client()
        guard = patch('pymysql.connect', side_effect=AssertionError('No DB in route tests'))
        guard.start()
        self.addCleanup(guard.stop)

    def sign_in(self, role='librarian'):
        with self.client.session_transaction() as session:
            session.update(user_id=9, username='staff', role=role, _account_csrf='token')

    def test_librarian_lands_on_all_records_without_barcode(self):  # 馆员进入管理页无需先输入条码即可查看全部记录。
        self.sign_in()
        context = {'loans': [
            {'loan_id': 1, 'reader_id': 2, 'username': 'alice', 'title': 'Book A', 'barcode': 'KB-1', 'borrowed_at': 'today', 'due_at': 'tomorrow', 'returned_at': None, 'loan_status': 'borrowed'},
            {'loan_id': 2, 'reader_id': 3, 'username': 'bob', 'title': 'Book B', 'barcode': 'KB-2', 'borrowed_at': 'yesterday', 'due_at': 'today', 'returned_at': 'today', 'loan_status': 'returned'},
        ], 'reader_query': '', 'book_query': '', 'status': '', 'page': 1, 'total_pages': 1, 'total_loans': 2, 'error': None}
        with patch.object(admin, 'load_records', return_value=context) as load:
            response = self.client.get('/desk')
        load.assert_called_once_with(reader_query='', book_query='', status='', page=1)
        html = response.get_data(as_text=True)
        self.assertIn('alice', html)
        self.assertIn('bob', html)
        self.assertIn('Not returned', html)
        self.assertIn('/desk/assist/return/1', html)
        self.assertNotIn('/desk/assist/return/2', html)

    def test_actions_require_role_and_csrf_and_use_session_staff(self):  # 代借代还检查角色和防伪令牌，馆员身份取自会话。
        self.sign_in('reader')
        with patch.object(admin, 'borrow_for_reader') as borrow, patch.object(admin, 'return_loan') as return_loan:
            self.client.post('/desk/assist/borrow', data={'csrf_token': 'token'})
            self.client.post('/desk/assist/return/1', data={'csrf_token': 'token'})
            borrow.assert_not_called()
            return_loan.assert_not_called()
            self.sign_in()
            self.assertEqual(self.client.post('/desk/assist/borrow').status_code, 400)
            self.assertEqual(self.client.post('/desk/assist/return/1').status_code, 400)
            self.client.post('/desk/assist/borrow', data={'csrf_token': 'token', 'reader_identifier': 'alice', 'barcode': 'KB-1', 'librarian_id': 999})
            borrow.assert_called_once_with('alice', 'KB-1', 9)
            self.client.post('/desk/assist/return/1', data={'csrf_token': 'token'})
            return_loan.assert_called_once_with(1, 9)
