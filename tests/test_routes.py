import unittest
from unittest.mock import patch, MagicMock
from werkzeug.security import generate_password_hash
from app import create_app
from app.services.catalogue_queries import CatalogueError
from app.services.circulation_service import DeskError

class RouteTests(unittest.TestCase):
    def setUp(self):
        self.app=create_app(); self.app.config.update(TESTING=True,SECRET_KEY='test-only')
        self.client=self.app.test_client()
        self.guard=patch('pymysql.connect',side_effect=AssertionError('Tests must not access shared database'))
        self.guard.start(); self.addCleanup(self.guard.stop)

    def login_session(self,role='reader'):
        with self.client.session_transaction() as s:
            s.update(user_id=2,username='test',role=role,reader_category='undergraduate' if role=='reader' else None)

    def post_auth(self, path, data=None):
        with self.client.session_transaction() as session:
            session['_account_csrf'] = 'test-csrf'
        payload = {'csrf_token': 'test-csrf'}
        if data:
            payload.update(data)
        return self.client.post(path, data=payload)

    def test_anonymous_protected_routes_redirect_to_login(self):
        for path in ['/catalogue','/title/1','/my/loans','/my/fees','/my/reservations','/desk','/inventory']:
            with self.subTest(path=path):
                response=self.client.get(path)
                self.assertEqual(response.status_code,302); self.assertIn('/login',response.location)

    def test_reader_cannot_invoke_librarian_mutations(self):
        self.login_session()
        with patch('app.blueprints.desk.load_circulation') as load:
            for path in ['/desk/overdue/generate', '/desk/collect']:
                self.assertEqual(self.client.post(path).status_code, 302)
            load.assert_not_called()

    def test_self_service_uses_session_identity_for_every_category(self):
        for category in ['undergraduate', 'postgraduate', 'teaching_staff']:
            with self.subTest(category=category):
                self.login_session()
                with self.client.session_transaction() as s:
                    s['reader_category'] = category
                service = MagicMock()
                with patch('app.blueprints.desk.load_circulation', return_value={'service': service}):
                    self.post_auth('/desk/borrow', {'reader_id': '999', 'barcode': ' KB-1 '})
                    service.self_borrow.assert_called_once_with(2, 'KB-1')
                    service.borrow.assert_not_called()
                    self.post_auth('/desk/return', {'reader_id': '999', 'barcode': ' KB-1 ', 'loan_id': '10'})
                    service.return_copy.assert_called_once_with('KB-1', reader_id=2, loan_id=10)

    def test_reader_desk_renders_search_and_own_loans(self):
        self.login_session()
        service = MagicMock()
        service.reader_desk_context.return_value = {
            'query': 'Algorithms', 'copies': [{'title': 'Algorithms', 'author': 'Author',
            'barcode': 'KB-1', 'status': 'available', 'location': 'A1'}],
            'loans': [{'title': 'My book', 'barcode': 'KB-2', 'borrowed_at': 'today', 'due_at': 'tomorrow'}],
            'error': None, 'truncated': False}
        with patch('app.blueprints.desk.load_circulation', return_value={'service': service}):
            response = self.client.get('/desk?q=Algorithms&reader_id=999')
        service.reader_desk_context.assert_called_once_with(2, 'Algorithms')
        self.assertEqual(response.status_code, 200)
        for text in [b'My active loans', b'KB-1', b'KB-2', b'Borrow', b'Return']:
            self.assertIn(text, response.data)

    def test_login_success_and_role_destination(self):
        for role,destination in [('reader','/my'),('librarian','/desk')]:
            with self.subTest(role=role), patch('app.blueprints.auth._find_user',return_value={'user_id':2,'username':'alice','password_hash':generate_password_hash('password'),'role':role,'reader_category':'undergraduate'}):
                self.post_auth('/logout')
                response=self.post_auth('/login', {'username':'alice','password':'password'})
                self.assertEqual(response.status_code,303); self.assertTrue(response.location.endswith(destination))
                with self.client.session_transaction() as s: self.assertEqual(s['user_id'],2)

    def test_invalid_credentials_do_not_create_session(self):
        for user in [None,{'password_hash':generate_password_hash('correct')}]:
            with self.subTest(user_exists=user is not None), patch('app.blueprints.auth._find_user',return_value=user):
                self.assertEqual(self.post_auth('/login', {'username':'alice','password':'wrong'}).status_code,401)
                with self.client.session_transaction() as s: self.assertNotIn('user_id',s)

    def test_login_database_failure_returns_503(self):
        with patch('app.blueprints.auth._find_user',side_effect=RuntimeError('unavailable')):
            self.assertEqual(self.post_auth('/login', {'username':'alice','password':'password'}).status_code,503)

    def test_logout_clears_authentication(self):
        self.login_session(); self.assertEqual(self.post_auth('/logout').status_code,303)
        with self.client.session_transaction() as s: self.assertNotIn('user_id',s)
        self.assertIn('/login',self.client.get('/catalogue').location)

    def test_safe_next_rejects_external_redirects(self):
        from app.blueprints.auth import _safe_next
        for value in [None,'','https://example.com','//example.com']:
            with self.subTest(value=value): self.assertIsNone(_safe_next(value))
        self.assertEqual(_safe_next('/catalogue'),'/catalogue')

    def test_librarian_borrow_and_return_forward_normalized_input(self):
        self.login_session('librarian'); service=MagicMock()
        with patch('app.blueprints.desk.load_circulation',return_value={'service':service}):
            self.assertEqual(self.post_auth('/desk/borrow',data={'reader_id':'2','barcode':' KB-1 '}).status_code,302)
            service.borrow.assert_called_once_with(2,'KB-1',2)
            self.assertEqual(self.post_auth('/desk/return',data={'barcode':' KB-1 ', 'loan_id':'10'}).status_code,302)
            service.return_copy.assert_called_once_with('KB-1', loan_id=10)

    def test_borrow_error_is_presented_to_user(self):
        self.login_session('librarian'); service=MagicMock(); service.borrow.side_effect=DeskError('reader blocked')
        with patch('app.blueprints.desk.load_circulation',return_value={'service':service}):
            self.post_auth('/desk/borrow',data={'reader_id':'2','barcode':'KB-1'})
        with self.client.session_transaction() as s: self.assertIn('reader blocked',[text for category,text in s['_flashes']])

    def test_missing_title_returns_404(self):
        self.login_session(); connection=MagicMock(); queries=MagicMock()
        queries.get_title.return_value=None; queries.get_copies_for_title.return_value=[]
        with patch('app.blueprints.catalogue.load_catalogue',return_value={'connect':connection,'queries':queries}):
            self.assertEqual(self.client.get('/title/999').status_code,404)

    def test_reservation_management_is_librarian_only(self):
        self.login_session()
        self.assertEqual(self.client.get('/desk/reservations').status_code,302)
        self.login_session('librarian')
        with patch('app.blueprints.reservations.load_reservations',return_value=None):
            self.assertEqual(self.client.get('/desk/reservations').status_code,200)

    def test_old_reservation_history_url_redirects(self):
        self.login_session('librarian')
        response=self.client.get('/desk/reservations/history?status=waiting')
        self.assertEqual(response.status_code,302)
        self.assertIn('/desk/reservations',response.location)

    def test_reservation_history_paginates_ten_per_page(self):
        self.login_session('librarian')
        connection=MagicMock()
        cursor=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=cursor
        queue_service=MagicMock()
        queue_service.RESERVATION_STATUSES=(
            'waiting','ready','fulfilled','cancelled','expired'
        )
        queue_service.count_reservations.return_value=25
        queue_service.get_reservation_history.return_value=[]
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'queue':queue_service}):
            response=self.client.get('/desk/reservations?page=2&status=waiting')
        self.assertEqual(response.status_code,200)
        queue_service.count_reservations.assert_called_once_with(
            cursor,status='waiting',book=None,reader=None
        )
        queue_service.get_reservation_history.assert_called_once_with(
            cursor,status='waiting',book=None,reader=None,limit=10,offset=10
        )
        self.assertIn(b'2 / 3',response.data)

    def test_history_renders_librarian_actions(self):
        self.login_session('librarian')
        connection=MagicMock()
        cursor=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=cursor
        queue_service=MagicMock()
        queue_service.RESERVATION_STATUSES=(
            'waiting','ready','fulfilled','cancelled','expired'
        )
        queue_service.count_reservations.return_value=2
        queue_service.get_reservation_history.return_value=[
            {'reservation_id':1,'status':'ready','username':'alice','title':'Book',
             'reserved_at':'2026-12-10','collect_deadline':'2026-12-13',
             'copy_barcode':'KB-1','row_number':1},
            {'reservation_id':2,'status':'waiting','username':'bob','title':'Book',
             'reserved_at':'2026-12-09','collect_deadline':None,
             'copy_barcode':None,'row_number':2},
        ]
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'queue':queue_service}):
            response=self.client.get('/desk/reservations')
        self.assertEqual(response.status_code,200)
        body=response.data
        self.assertIn(b'/desk/collect',body)
        self.assertIn(b'/desk/reservations/1/extend',body)
        self.assertIn(b'/desk/reservations/1/cancel',body)
        self.assertIn(b'/desk/reservations/2/cancel',body)
        self.assertNotIn(b'/desk/reservations/2/extend',body)

    def test_librarian_can_cancel_and_extend_from_history(self):
        self.login_session('librarian')
        connection=MagicMock()
        cursor=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=cursor
        service=MagicMock()
        service.extend_collection_deadline.return_value='2026-12-15 12:00:00'
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'collection':service}):
            response=self.post_auth(
                '/desk/reservations/7/cancel?page=2&status=ready&book=Alg&reader=alice'
            )
            self.assertEqual(response.status_code,302)
            self.assertIn('page=2',response.location)
            self.assertIn('status=ready',response.location)
            service.cancel_reservation_as_librarian.assert_called_once_with(cursor,7)
            response=self.post_auth(
                '/desk/reservations/8/extend?page=1',
                data={'days':'3'},
            )
            self.assertEqual(response.status_code,302)
            service.extend_collection_deadline.assert_called_once_with(cursor,8,3)
        self.assertEqual(connection.commit.call_count,2)

    def test_admin_reservation_actions_require_csrf(self):
        self.login_session('librarian')
        with patch('app.blueprints.reservations.load_reservations') as load:
            for path in [
                '/desk/reservations/7/cancel',
                '/desk/reservations/7/extend',
            ]:
                with self.subTest(path=path):
                    self.assertEqual(self.client.post(path).status_code,400)
        load.assert_not_called()

    def test_reader_can_cancel_selected_reservations(self):
        self.login_session()
        connection=MagicMock()
        cursor=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=cursor
        service=MagicMock()
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'collection':service}):
            response=self.post_auth('/reservations/cancel',
                                    data={'reservation_ids':['1','2']})
        self.assertEqual(response.status_code,302)
        self.assertEqual(service.cancel_reservation.call_count,2)
        self.assertEqual(connection.commit.call_count,2)

    def test_cancel_keeps_going_when_one_reservation_fails(self):
        self.login_session()
        connection=MagicMock()
        cursor=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=cursor
        service=MagicMock()
        service.cancel_reservation.side_effect=[Exception('already gone'),None]
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'collection':service}):
            response=self.post_auth('/reservations/cancel',
                                    data={'reservation_ids':['1','2']})
        self.assertEqual(response.status_code,302)
        self.assertEqual(service.cancel_reservation.call_count,2)
        self.assertEqual(connection.commit.call_count,1)
        with self.client.session_transaction() as s:
            messages=' '.join(text for _category,text in s.get('_flashes',[]))
        self.assertIn('Cancelled 1',messages)
        self.assertIn('already gone',messages)

    def test_user_menu_shows_messages_and_unread_indicator(self):
        self.login_session()
        with patch('app.blueprints.auth.unread_count',return_value=2):
            response=self.client.get('/my/loans')
        self.assertEqual(response.status_code,200)
        for text in [b'notice-bell', b'data-unread-count', b'>2<', b'Account settings']:
            self.assertIn(text,response.data)
        self.assertIn(b'action="/logout"',response.data)

    def test_reader_can_place_reservation(self):
        self.login_session()
        connection=MagicMock(); cursor=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=cursor
        cursor.fetchone.side_effect=[{'1':1},None,{'copy_id':5},{'status':'ready'}]
        queue_service=MagicMock(); queue_service.create_reservation.return_value=99
        allocation=MagicMock()
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'queue':queue_service,'allocation':allocation}):
            response=self.post_auth('/title/2/reserve')
        self.assertEqual(response.status_code,302)
        self.assertTrue(response.location.endswith('/my/reservations'))
        queue_service.create_reservation.assert_called_once_with(cursor,2,2)
        allocation.allocate_available_copy.assert_called_once_with(cursor,5)
        connection.commit.assert_called_once()

    def test_duplicate_reservation_is_rejected(self):
        self.login_session()
        connection=MagicMock(); cursor=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=cursor
        cursor.fetchone.side_effect=[{'1':1},{'1':1}]
        queue_service=MagicMock()
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'queue':queue_service,'allocation':MagicMock()}):
            response=self.post_auth('/title/2/reserve')
        self.assertEqual(response.status_code,302)
        self.assertTrue(response.location.endswith('/my/reservations'))
        queue_service.create_reservation.assert_not_called()

    def test_reservation_writes_require_csrf(self):
        self.login_session()
        with patch('app.blueprints.reservations.load_reservations') as load:
            self.assertEqual(self.client.post('/title/2/reserve').status_code,400)
            self.assertEqual(
                self.client.post('/reservations/cancel',
                                 data={'reservation_ids':['1']}).status_code,
                400,
            )
            self.assertEqual(
                self.client.post('/reservations/1/cancel').status_code,400
            )
        load.assert_not_called()

    def test_processed_reservations_are_separated_from_active(self):
        self.login_session()
        rows=[
            {'reservation_id':1,'title_id':2,'title':'Waiting Book','author':'A',
             'status':'waiting','reserved_at':'2026-12-01','collect_deadline':None,'queue_position':1},
            {'reservation_id':2,'title_id':3,'title':'Ready Book','author':'B',
             'status':'ready','reserved_at':'2026-12-02','collect_deadline':'2026-12-05','queue_position':None},
            {'reservation_id':3,'title_id':4,'title':'Fulfilled Book','author':'C',
             'status':'fulfilled','reserved_at':'2026-11-03','collect_deadline':None,'queue_position':None},
            {'reservation_id':4,'title_id':5,'title':'Cancelled Book','author':'D',
             'status':'cancelled','reserved_at':'2026-11-04','collect_deadline':None,'queue_position':None},
            {'reservation_id':5,'title_id':6,'title':'Expired Book','author':'E',
             'status':'expired','reserved_at':'2026-11-05','collect_deadline':None,'queue_position':None},
        ]
        connection=MagicMock()
        connection.__enter__.return_value=connection
        connection.cursor.return_value.__enter__.return_value=MagicMock()
        queue_service=MagicMock(); queue_service.get_reader_reservations.return_value=rows
        with patch('app.blueprints.reservations.load_reservations',
                   return_value={'connect':MagicMock(return_value=connection),
                                 'expiration':MagicMock(),'queue':queue_service}):
            response=self.client.get('/my/reservations')
        self.assertEqual(response.status_code,200)
        self.assertIn(b'name="csrf_token"',response.data)
        body=response.data.decode()
        main_part,processed_part=body.split('Processed reservations',1)
        self.assertIn('Waiting Book',main_part)
        self.assertIn('Ready Book',main_part)
        for title in ['Fulfilled Book','Cancelled Book','Expired Book']:
            self.assertNotIn(title,main_part)
            self.assertIn(title,processed_part)


class CatalogueRouteTests(unittest.TestCase):
    # 构造一个不能访问真实数据库的测试客户端。
    def setUp(self):
        self.app=create_app(); self.app.config.update(TESTING=True,SECRET_KEY='test-only')
        self.client=self.app.test_client()
        self.guard=patch('pymysql.connect',side_effect=AssertionError('Tests must not access shared database'))
        self.guard.start(); self.addCleanup(self.guard.stop)

    # 用给定角色登录测试客户端。
    def login_session(self,role='reader'):
        with self.client.session_transaction() as s:
            s.update(user_id=2,username='test',role=role,reader_category='undergraduate' if role=='reader' else None,_account_csrf='test-csrf')

    # 带上有效 CSRF 令牌 POST，并合并额外表单数据。
    def post(self,path,data=None):
        payload={'csrf_token':'test-csrf'}
        if data:
            payload.update(data)
        return self.client.post(path,data=payload)

    # 用 mock 替换 load_catalogue，返回模拟连接和查询对象。
    def _catalogue(self, queries=None):
        return patch(
            'app.blueprints.catalogue.load_catalogue',
            return_value={'connect': MagicMock(), 'queries': queries or MagicMock()},
        )

    # 把当前 flash 消息拼成一个字符串返回。
    def _flashes(self):
        with self.client.session_transaction() as s:
            return ' '.join(text for _category, text in s.get('_flashes', []))

    # 测试库存页对匿名用户和读者重定向，只允许馆员。
    def test_inventory_page_requires_librarian(self):
        self.assertEqual(self.client.get('/inventory').status_code,302)  # anonymous
        self.login_session('reader')
        self.assertEqual(self.client.get('/inventory').status_code,302)  # reader
        self.login_session('librarian')
        queries=MagicMock()
        queries.get_all_titles.return_value=[]
        queries.get_categories.return_value=[]
        with self._catalogue(queries):
            self.assertEqual(self.client.get('/inventory').status_code,200)

    # 测试馆员能打开编辑书名表单页。
    def test_edit_title_page_renders_for_librarian(self):
        self.login_session('librarian')
        queries=MagicMock()
        queries.get_title.return_value={
            'title_id':1,'isbn':'9780132350884','title':'Clean Code',
            'author':'Robert C. Martin','category':'Computing',
            'description':'','has_digital_version':0,'cover_url':'',
        }
        queries.get_categories.return_value=[]
        with self._catalogue(queries):
            self.assertEqual(self.client.get('/titles/1/edit').status_code,200)

    # 测试合法的书名提交会调用 create_title 并提示成功。
    def test_create_title_success(self):
        self.login_session('librarian')
        queries=MagicMock()
        with self._catalogue(queries):
            self.assertEqual(
                self.post('/titles',data={'isbn':'1','title':'T','author':'A','category':'C'}).status_code,
                302,
            )
        queries.create_title.assert_called_once()
        self.assertIn('Title added.', self._flashes())

    # 测试校验错误会通过 flash 提示给用户。
    def test_create_title_validation_error_flashed(self):
        self.login_session('librarian')
        queries=MagicMock()
        queries.create_title.side_effect=CatalogueError('ISBN is required.')
        with self._catalogue(queries):
            self.assertEqual(
                self.post('/titles',data={'isbn':'','title':'T','author':'A','category':'C'}).status_code,
                302,
            )
        self.assertIn('ISBN is required.', self._flashes())

    # 测试注册可借副本会同时把它分配给等待的读者。
    def test_create_copy_success(self):
        self.login_session('librarian')
        queries=MagicMock()
        queries.find_title_id_by_name.return_value=1
        queries.create_copy.return_value=42
        allocation=MagicMock()
        with self._catalogue(queries), patch(
            'app.blueprints.catalogue.load_reservations',
            return_value={'allocation':allocation},
        ):
            self.assertEqual(
                self.post('/copies',data={'title':'Clean Code','barcode':'KB-1','status':'available'}).status_code,
                302,
            )
        queries.find_title_id_by_name.assert_called_once()
        queries.create_copy.assert_called_once()
        allocation.allocate_available_copy.assert_called_once()
        self.assertEqual(allocation.allocate_available_copy.call_args.args[1],42)
        self.assertIn('Copy registered.', self._flashes())

    # 测试注册非可借副本不会触发分配。
    def test_create_nonavailable_copy_does_not_allocate(self):
        self.login_session('librarian')
        queries=MagicMock()
        queries.find_title_id_by_name.return_value=1
        queries.create_copy.return_value=42
        allocation=MagicMock()
        with self._catalogue(queries), patch(
            'app.blueprints.catalogue.load_reservations',
            return_value={'allocation':allocation},
        ):
            self.assertEqual(
                self.post('/copies',data={'title':'Clean Code','barcode':'KB-2','status':'damaged'}).status_code,
                302,
            )
        allocation.allocate_available_copy.assert_not_called()

    # 测试书名不存在时显示错误并保留已填字段。
    def test_create_copy_unknown_title_preserves_input(self):
        self.login_session('librarian')
        queries=MagicMock()
        queries.find_title_id_by_name.return_value=None
        queries.get_all_titles.return_value=[]
        queries.get_categories.return_value=[]
        with self._catalogue(queries):
            response=self.post(
                '/copies',
                data={'title':'No Such Book','barcode':'KB-123','status':'available','location':''},
            )
        self.assertEqual(response.status_code,200)
        html=response.get_data(as_text=True)
        self.assertIn('That title does not exist.', html)
        self.assertIn('No Such Book', html)
        self.assertIn('KB-123', html)
        queries.create_copy.assert_not_called()

    # 测试修改借出中副本的状态会提示 on-loan 拒绝信息。
    def test_update_copy_status_rejects_borrowed(self):
        self.login_session('librarian')
        queries=MagicMock()
        queries.update_copy_status.side_effect=CatalogueError(
            'This copy is currently on loan or reserved and cannot be changed here.'
        )
        with self._catalogue(queries):
            self.assertEqual(
                self.post('/copies/2/status',data={'title_id':'1','status':'lost','location':''}).status_code,
                302,
            )
        self.assertIn('on loan or reserved', self._flashes())

    # 测试把副本改成可借会触发分配给等待读者。
    def test_update_copy_status_available_allocates(self):
        self.login_session('librarian')
        queries=MagicMock()
        allocation=MagicMock()
        with self._catalogue(queries), patch(
            'app.blueprints.catalogue.load_reservations',
            return_value={'allocation':allocation},
        ):
            self.assertEqual(
                self.post('/copies/2/status',data={'title_id':'1','status':'available','location':''}).status_code,
                302,
            )
        allocation.allocate_available_copy.assert_called_once()
        self.assertEqual(allocation.allocate_available_copy.call_args.args[1],2)

    # 测试读者会被挡在所有 catalogue 写接口之外。
    def test_reader_cannot_invoke_catalogue_mutations(self):
        self.login_session('reader')
        queries=MagicMock()
        with self._catalogue(queries):
            for path in ['/titles','/titles/1','/copies','/copies/1/status']:
                with self.subTest(path=path):
                    self.assertEqual(self.post(path).status_code,302)
        queries.create_title.assert_not_called()
        queries.update_title.assert_not_called()
        queries.create_copy.assert_not_called()
        queries.update_copy_status.assert_not_called()

    # 测试目录页把搜索和筛选参数正确传给查询函数。
    def test_catalogue_index_passes_search_and_filters_to_queries(self):
        self.login_session('reader')
        queries = MagicMock()
        queries.get_categories.return_value = []
        queries.count_titles_matching.return_value = 0
        queries.search_titles.return_value = []
        with self._catalogue(queries):
            response = self.client.get(
                '/catalogue?q=algo&field=title&category=Computing&available=1'
            )
        self.assertEqual(response.status_code, 200)
        count_kwargs = queries.count_titles_matching.call_args.kwargs
        self.assertEqual(count_kwargs['q'], 'algo')
        self.assertEqual(count_kwargs['field'], 'title')
        self.assertEqual(count_kwargs['category'], 'Computing')
        self.assertTrue(count_kwargs['available_only'])
        search_kwargs = queries.search_titles.call_args.kwargs
        self.assertEqual(search_kwargs['q'], 'algo')
        self.assertEqual(search_kwargs['field'], 'title')
        self.assertEqual(search_kwargs['category'], 'Computing')
        self.assertTrue(search_kwargs['available_only'])
        self.assertEqual(search_kwargs['limit'], 12)
        self.assertEqual(search_kwargs['offset'], 0)

    # 测试第二页请求正确的 12 行 offset。
    def test_catalogue_index_paginates_with_offset(self):
        self.login_session('reader')
        queries = MagicMock()
        queries.get_categories.return_value = []
        queries.count_titles_matching.return_value = 30  # 30 titles -> 3 pages
        queries.search_titles.return_value = []
        with self._catalogue(queries):
            response = self.client.get('/catalogue?page=2')
        self.assertEqual(response.status_code, 200)
        search_kwargs = queries.search_titles.call_args.kwargs
        self.assertEqual(search_kwargs['offset'], 12)
        self.assertEqual(search_kwargs['limit'], 12)

    # 测试分页链接保留当前搜索和筛选参数。
    def test_catalogue_pagination_links_preserve_filters(self):
        self.login_session('reader')
        queries = MagicMock()
        queries.get_categories.return_value = []
        queries.count_titles_matching.return_value = 30
        queries.search_titles.return_value = []
        with self._catalogue(queries):
            response = self.client.get(
                '/catalogue?q=algo&field=title&category=Computing&available=1'
            )
        html = response.get_data(as_text=True)
        # Pagination links must keep the current search and filter parameters.
        self.assertIn('page=2', html)
        self.assertIn('q=algo', html)
        self.assertIn('field=title', html)
        self.assertIn('category=Computing', html)
        self.assertIn('available=1', html)
