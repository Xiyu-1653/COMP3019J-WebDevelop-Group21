import unittest
from unittest.mock import MagicMock, patch
from app.services import reservation_allocation as allocation, reservation_collection as collection, reservation_expiration as expiration, reservation_queue as queue

# 预约模块的单元测试：用假的数据库对象 MagicMock 模拟数据库，不需要连接真实数据库。
class ReservationTests(unittest.TestCase):
    # 测试 get_waiting_queue：排队位置从 1 开始重新编号（1、2……）。
    def test_waiting_queue_positions_renumber_from_one(self):
        c=MagicMock(); c.fetchall.return_value=[
            {'reservation_id':3,'username':'frank'},
            {'reservation_id':4,'username':'grace'},
        ]
        rows=queue.get_waiting_queue(c,2)
        self.assertEqual([r['queue_position'] for r in rows],[1,2])
        self.assertEqual([r['reservation_id'] for r in rows],[3,4])

    # 测试历史页查询：状态、书名、读者三个筛选条件都能拼进 SQL，序号从 offset+1 开始（第 2 页从 11 开始）。
    def test_reservation_history_filters_status_book_and_reader(self):
        c=MagicMock(); c.fetchall.return_value=[{'reservation_id':2},{'reservation_id':3}]
        rows=queue.get_reservation_history(
            c,status='expired',book='Algorithms',reader='alice',limit=10,offset=10
        )
        self.assertEqual([r['row_number'] for r in rows],[11,12])
        sql,params=c.execute.call_args.args
        self.assertIn('r.status = %s',sql)
        self.assertIn('t.title LIKE %s',sql)
        self.assertIn('u.username LIKE %s',sql)
        self.assertIn('ORDER BY r.reserved_at DESC',sql)
        self.assertIn('OFFSET %s',sql)
        self.assertEqual(params,['expired','%Algorithms%','%alice%',10,10])

    # 测试历史页查询：非法状态值直接忽略，不产生 WHERE 条件，默认取 200 条。
    def test_reservation_history_ignores_unknown_status(self):
        c=MagicMock(); c.fetchall.return_value=[]
        queue.get_reservation_history(c,status='bogus')
        sql,params=c.execute.call_args.args
        self.assertNotIn('WHERE',sql)
        self.assertEqual(params,[200,0])

    # 测试 count_reservations：计数查询使用的筛选条件和历史查询一致。
    def test_count_reservations_uses_the_same_filters(self):
        c=MagicMock(); c.fetchone.return_value={'total':12}
        total=queue.count_reservations(c,status='waiting',book='Algorithms',reader='alice')
        self.assertEqual(total,12)
        sql,params=c.execute.call_args.args
        self.assertIn('COUNT(*)',sql)
        self.assertIn('r.status = %s',sql)
        self.assertIn('t.title LIKE %s',sql)
        self.assertIn('u.username LIKE %s',sql)
        self.assertEqual(params,['waiting','%Algorithms%','%alice%'])

    # 测试分配副本：把预约改成 ready、副本改成 reserved，并给读者发通知。
    def test_allocate_available_copy_and_notify(self):
        c=MagicMock(); c.fetchone.side_effect=[{'title_id':1,'status':'available'},{'config_value':'3'}]
        with patch.object(allocation,'get_first_waiting_reservation',return_value={'reservation_id':7,'reader_id':2}) as head:
            self.assertEqual(allocation.allocate_available_copy(c,4),7)
            head.assert_called_once_with(c,1,lock=True)
        sql=' '.join(x.args[0] for x in c.execute.call_args_list)
        self.assertIn("status = 'ready'",sql); self.assertIn("status = 'reserved'",sql)
        self.assertIn('INSERT INTO notification',sql)

    # 测试分配副本：副本不存在或状态不是可借时不做任何修改，返回 None。
    def test_allocation_rejects_missing_or_unavailable_copy(self):
        for row in [None,{'status':'borrowed'},{'status':'reserved'}]:
            with self.subTest(row=row):
                c=MagicMock(); c.fetchone.return_value=row
                self.assertIsNone(allocation.allocate_available_copy(c,4))
                self.assertEqual(c.execute.call_count,1)

    # 测试分配副本：没人排队时只查了一次，不写数据库，返回 None。
    def test_allocation_with_empty_queue_does_not_write(self):
        c=MagicMock(); c.fetchone.return_value={'title_id':1,'status':'available'}
        with patch.object(allocation,'get_first_waiting_reservation',return_value=None):
            self.assertIsNone(allocation.allocate_available_copy(c,4))
        self.assertEqual(c.execute.call_count,1)

    # 测试分配副本：缺少 collection_window_days 配置时报 ValueError。
    def test_allocation_requires_configuration(self):
        c=MagicMock(); c.fetchone.side_effect=[{'title_id':1,'status':'available'},None]
        with patch.object(allocation,'get_first_waiting_reservation',return_value={'reservation_id':7}):
            with self.assertRaisesRegex(ValueError,'configuration'): allocation.allocate_available_copy(c,4)

    # 测试旧的领取入口：会转发给 collect_with_cursor，传入的借期 999 被忽略。
    def test_collect_ready_reservation(self):
        cursor = MagicMock()
        with patch.object(collection, 'process_expired_reservations') as expire, patch(
            'app.services.circulation_collection.collect_with_cursor', return_value=42
        ) as checkout:
            self.assertEqual(collection.collect_reservation(cursor, 7, 1, 999), 42)
        expire.assert_called_once_with(cursor)
        checkout.assert_called_once_with(cursor, 7, 1)

    # 测试旧的领取入口：领取失败时会转成 ReservationError 抛出。
    def test_collect_nonready_reservation_rejected(self):
        c=MagicMock(); c.fetchone.return_value=None
        with patch.object(collection,'process_expired_reservations'), \
             patch.object(collection,'send_collection_reminders'):
            with self.assertRaises(collection.ReservationError): collection.collect_reservation(c,7,1,14)
        self.assertEqual(c.execute.call_count,1)

    # 测试取消排队中的预约：只把预约改成 cancelled，不动副本表。
    def test_cancel_waiting_reservation(self):
        c=MagicMock()
        c.fetchone.return_value={
            'reservation_id':5,'reader_id':2,'status':'waiting','allocated_copy_id':None,
        }
        collection.cancel_reservation(c,5,2)
        sql=' '.join(x.args[0] for x in c.execute.call_args_list)
        self.assertIn("status = 'cancelled'",sql)
        self.assertNotIn("UPDATE copy",sql)

    # 测试取消待领取的预约：副本改回 available，并尝试转给下一位。
    def test_cancel_ready_reservation_releases_and_reallocs(self):
        c=MagicMock()
        c.fetchone.side_effect=[
            {'reservation_id':5,'reader_id':2,'status':'ready','allocated_copy_id':4},
            {'status':'reserved'},
        ]
        with patch.object(collection,'allocate_available_copy') as allocate:
            collection.cancel_reservation(c,5,2)
        allocate.assert_called_once_with(c,4)
        sql=' '.join(x.args[0] for x in c.execute.call_args_list)
        self.assertIn("status = 'cancelled'",sql)
        self.assertIn("UPDATE copy SET status = 'available'",sql)

    # 测试取消预约：不能取消别人的预约，已结束的预约也不能再取消。
    def test_cancel_rejects_other_reader_and_closed_status(self):
        c=MagicMock()
        c.fetchone.return_value={
            'reservation_id':5,'reader_id':3,'status':'waiting','allocated_copy_id':None,
        }
        with self.assertRaisesRegex(collection.ReservationError,'own'):
            collection.cancel_reservation(c,5,2)
        c=MagicMock()
        c.fetchone.return_value={
            'reservation_id':5,'reader_id':2,'status':'fulfilled','allocated_copy_id':None,
        }
        with self.assertRaisesRegex(collection.ReservationError,'cancelled'):
            collection.cancel_reservation(c,5,2)

    # 测试管理员取消：不检查预约归属，任何人的预约都能取消。
    def test_librarian_can_cancel_any_reservation(self):
        c=MagicMock()
        c.fetchone.return_value={
            'reservation_id':5,'reader_id':3,'status':'waiting','allocated_copy_id':None,
        }
        collection.cancel_reservation_as_librarian(c,5)
        sql=' '.join(x.args[0] for x in c.execute.call_args_list)
        self.assertIn("status = 'cancelled'",sql)

    # 测试延期：把待领取预约的截止时间加上指定天数，并通知读者，返回新时间。
    def test_extend_ready_deadline_and_notify(self):
        c=MagicMock()
        c.fetchone.side_effect=[
            {'reader_id':2,'status':'ready','collect_deadline':'2026-12-13 12:00:00'},
            {'collect_deadline':'2026-12-16 12:00:00'},
        ]
        self.assertEqual(
            collection.extend_collection_deadline(c,7,3),
            '2026-12-16 12:00:00',
        )
        sql=' '.join(x.args[0] for x in c.execute.call_args_list)
        self.assertIn('DATE_ADD(collect_deadline, INTERVAL %s DAY)',sql)
        self.assertIn('INSERT INTO notification',sql)

    # 测试延期：不是待领取状态的预约不能延期，会报错。
    def test_extend_rejects_non_ready_reservation(self):
        c=MagicMock()
        c.fetchone.return_value={
            'reader_id':2,'status':'waiting','collect_deadline':None,
        }
        with self.assertRaisesRegex(collection.ReservationError,'ready'):
            collection.extend_collection_deadline(c,7,3)

    # 测试到期提醒：24 小时内到期的待领取预约会收到一条提醒。
    def test_collection_reminder_created_once_per_reservation(self):
        c=MagicMock()
        c.fetchall.return_value=[{'reservation_id':7,'reader_id':2}]
        c.fetchone.return_value=None
        self.assertEqual(expiration.send_collection_reminders(c),1)
        sql=' '.join(x.args[0] for x in c.execute.call_args_list)
        self.assertIn('collect_deadline <= DATE_ADD(NOW(), INTERVAL 1 DAY)',sql)
        insert=[x for x in c.execute.call_args_list if 'INSERT INTO notification' in x.args[0]][0]
        self.assertEqual(insert.args[1],(2,7,expiration.REMINDER_MESSAGE))

    # 测试到期提醒：同一预约已提醒过就不再重复插入，返回 0。
    def test_collection_reminder_skips_existing_message(self):
        c=MagicMock()
        c.fetchall.return_value=[{'reservation_id':7,'reader_id':2}]
        c.fetchone.return_value={'exists':1}
        self.assertEqual(expiration.send_collection_reminders(c),0)
        sql=' '.join(x.args[0] for x in c.execute.call_args_list)
        self.assertNotIn('INSERT INTO notification',sql)

    # 测试过期处理：缺少 collection_window_days 配置时报 ValueError。
    def test_expiration_requires_configuration(self):
        c=MagicMock(); c.fetchone.return_value=None
        with self.assertRaises(ValueError): expiration.process_expired_reservations(c)

    # 测试过期处理：没有过期预约时不改任何数据，返回 0。
    def test_no_expired_reservations_makes_no_updates(self):
        c=MagicMock(); c.fetchone.return_value={'config_value':'3'}; c.fetchall.return_value=[]
        self.assertEqual(expiration.process_expired_reservations(c),0)
        self.assertEqual(c.execute.call_count,2)

    # 测试整天模式过期：whole_day=True 时用“截止日期 <= 今天”作为条件。
    def test_whole_day_expiration_uses_todays_date(self):
        c=MagicMock(); c.fetchone.return_value={'config_value':'3'}; c.fetchall.return_value=[]
        self.assertEqual(expiration.process_expired_reservations(c,whole_day=True),0)
        sql=c.execute.call_args_list[1].args[0]
        self.assertIn('DATE(collect_deadline) <= CURDATE()',sql)

    # 测试每日脚本：会用 whole_day=True 处理过期、发提醒并提交数据库。
    def test_daily_script_expires_the_whole_day(self):
        import io
        from contextlib import redirect_stdout
        from scripts import expire_reservations
        connection=MagicMock()
        connection.__enter__.return_value=connection
        cursor=MagicMock()
        connection.cursor.return_value.__enter__.return_value=cursor
        with patch.object(expire_reservations,'connect',return_value=connection), \
             patch.object(expire_reservations,'process_expired_reservations',return_value=1) as process, \
             patch.object(expire_reservations,'send_collection_reminders',return_value=2) as remind, \
             redirect_stdout(io.StringIO()):
            expire_reservations.main()
        process.assert_called_once_with(cursor,whole_day=True)
        remind.assert_called_once_with(cursor)
        connection.commit.assert_called_once()

    # 测试过期处理：有人排队就把副本转给队首（预约变 ready），没人排队就放回可借。
    def test_expired_copy_released_or_passed_to_queue_head(self):
        for next_reader in [None,{'reservation_id':8,'reader_id':3}]:
            with self.subTest(next_reader=next_reader):
                c=MagicMock(); c.fetchone.return_value={'config_value':'3'}
                c.fetchall.return_value=[{'reservation_id':7,'reader_id':2,'title_id':1,'allocated_copy_id':4}]
                with patch.object(expiration,'get_first_waiting_reservation',return_value=next_reader):
                    self.assertEqual(expiration.process_expired_reservations(c),1)
                sql=' '.join(x.args[0] for x in c.execute.call_args_list)
                self.assertIn("status = 'expired'",sql)
                self.assertIn("status = 'ready'" if next_reader else "status = 'available'",sql)
                notices=[x for x in c.execute.call_args_list if 'INSERT INTO notification' in x.args[0]]
                self.assertEqual(len(notices),2 if next_reader else 1)
