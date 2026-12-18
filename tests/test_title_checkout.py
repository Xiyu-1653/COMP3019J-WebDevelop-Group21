"""Catalogue checkout entry, permissions, source-copy validation and feedback."""
import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from app.services import circulation_service as service


class TitleCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY='test')
        self.client = self.app.test_client()
        guard = patch('pymysql.connect', side_effect=AssertionError('No database in route tests'))
        guard.start()
        self.addCleanup(guard.stop)

    def sign_in(self, role='reader'):
        with self.client.session_transaction() as session:
            session.update(user_id=2, username='alice', role=role, _account_csrf='token')

    def test_title_checkout_uses_session_and_returns_to_details(self):  # 从详情页借书用会话身份，忽略伪造的读者 ID，完成后返回原书详情。
        self.sign_in()
        with patch.object(service, 'self_borrow', return_value='2026-12-16 12:00:00') as borrow:
            response = self.client.post('/desk/titles/1/borrow', data={
                'barcode': ' KB-1 ', 'csrf_token': 'token', 'reader_id': 999,
                'next': 'https://example.com',
            })
        borrow.assert_called_once_with(2, 'KB-1', title_id=1)
        self.assertTrue(response.location.endswith('/title/1'))
        with self.client.session_transaction() as session:
            messages = ' '.join(text for _, text in session['_flashes'])
        self.assertIn('2026-12-16', messages)

    def test_stale_availability_returns_business_error_to_details(self):  # 页面显示可借但副本已被借走时，返回详情页提示不可借。
        self.sign_in()
        with patch.object(service, 'self_borrow', side_effect=service.DeskError('This item is currently unavailable for checkout.')):
            response = self.client.post('/desk/titles/1/borrow', data={'barcode': 'KB-1', 'csrf_token': 'token'})
        self.assertTrue(response.location.endswith('/title/1'))
        with self.client.session_transaction() as session:
            self.assertIn('unavailable', session['_flashes'][0][1])

    def test_missing_csrf_and_wrong_role_do_not_borrow(self):  # 未登录、缺少令牌或角色错误时，不调用借阅服务。
        with patch.object(service, 'self_borrow') as borrow:
            self.assertEqual(self.client.post('/desk/titles/1/borrow').status_code, 302)
            self.sign_in()
            self.assertEqual(self.client.post('/desk/titles/1/borrow').status_code, 400)
            self.sign_in('librarian')
            self.assertEqual(self.client.post('/desk/titles/1/borrow', data={'csrf_token': 'token'}).status_code, 302)
        borrow.assert_not_called()

    def test_wrong_title_cannot_checkout_a_different_copy(self):  # 条码不属于当前书目时，不能创建借阅或提交。
        with patch.object(service, 'connect') as connect, patch.object(
            service, '_lock_copy', return_value={'title_id': 2}
        ), patch.object(service, '_issue_loan') as issue:
            with self.assertRaisesRegex(service.DeskError, 'does not belong'):
                service.self_borrow(2, 'KB-1', title_id=1)
            issue.assert_not_called()
            connect.return_value.__enter__.return_value.commit.assert_not_called()

    def test_copy_table_buttons_do_not_replace_staff_actions(self):  # 读者借阅按钮不能覆盖馆员的管理操作。
        queries = MagicMock()
        queries.get_title.return_value = {
            'title_id': 1, 'title': 'Book', 'author': 'Author', 'isbn': '1',
            'category': 'Test', 'total_copies': 2, 'available_copies': 1,
            'description': '', 'cover_url': None, 'has_digital_version': False,
        }
        queries.get_copies_for_title.return_value = [
            {'copy_id': 1, 'barcode': 'KB-1', 'status': 'available', 'location': 'A'},
            {'copy_id': 2, 'barcode': 'KB-2', 'status': 'borrowed', 'location': 'A'},
        ]
        with patch('app.blueprints.catalogue.load_catalogue', return_value={'queries': queries, 'connect': MagicMock()}):
            self.sign_in()
            response = self.client.get('/title/1')
            html = response.get_data(as_text=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(html.count('/desk/titles/1/borrow'), 2)
            self.assertIn('disabled>Borrow', html)
            self.assertIn('View My loans', html)
            self.assertIn('name="csrf_token"', html)
            self.sign_in('librarian')
            html = self.client.get('/title/1').get_data(as_text=True)
            self.assertNotIn('/desk/titles/1/borrow', html)
            self.assertIn('/copies/1/status', html)
