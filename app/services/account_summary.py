# 汇总读者的借阅、预约和欠费情况，列出近期需要归还或领取的书。
"""Read-only reader overview; all deadlines use the database clock."""

from app.db import connect
from app.services.circulation_service import GRADUATION_FIELDS


# 在同一事务里汇总当前读者的借阅、预约和欠费，首页只读取数据。
def load_reader_dashboard(reader_id):
    """Read one reader's summary and bounded action lists in one transaction.

    Expired ready reservations are excluded without modifying queue state.
    Reservation transitions remain the reservation module's responsibility.
    """
    with connect() as connection, connection.cursor() as cursor:
        # 只统计未归还的借阅，用数据库时间区分已逾期和未来三天内到期的书。
        cursor.execute(
            f"""
            SELECT u.graduation_date, {GRADUATION_FIELDS},
                   COUNT(l.loan_id) AS on_loan,
                   COALESCE(SUM(due_at <= NOW()), 0) AS overdue,
                   COALESCE(SUM(due_at > NOW() AND
                       due_at <= DATE_ADD(NOW(), INTERVAL 3 DAY)), 0) AS due_soon
            FROM user AS u LEFT JOIN loan AS l
              ON l.reader_id = u.user_id AND l.returned_at IS NULL
            WHERE u.user_id = %s
            GROUP BY u.user_id
            """, (reader_id,),
        )
        summary = dict(cursor.fetchone())
        # 超过取书期限的预约不计入待取数量，预约状态由预约模块更新。
        cursor.execute(
            """
            SELECT COALESCE(SUM(status = 'waiting'), 0) AS waiting,
                   COALESCE(SUM(status = 'ready' AND collect_deadline > NOW()), 0) AS ready
            FROM reservation WHERE reader_id = %s
            """, (reader_id,),
        )
        summary.update(cursor.fetchone())
        # 通过借阅记录确定费用归属，没有欠费时金额显示为零。
        cursor.execute(
            """
            SELECT COUNT(*) AS unpaid_count, COALESCE(SUM(f.amount), 0) AS unpaid_amount
            FROM fee AS f JOIN loan AS l USING (loan_id)
            WHERE l.reader_id = %s AND f.status = 'unpaid'
            """, (reader_id,),
        )
        summary.update(cursor.fetchone())
        # 优先显示最早到期的五条在借记录。
        cursor.execute(
            """
            SELECT l.loan_id, l.due_at, (l.due_at <= NOW()) AS overdue,
                   (l.due_at > NOW() AND l.due_at <= DATE_ADD(NOW(), INTERVAL 3 DAY)) AS due_soon,
                   t.title_id, t.title
            FROM loan AS l JOIN copy AS c USING (copy_id)
            JOIN title AS t USING (title_id)
            WHERE l.reader_id = %s AND l.returned_at IS NULL
            ORDER BY l.due_at, l.loan_id LIMIT 5
            """, (reader_id,),
        )
        loans = cursor.fetchall()
        # 只列出仍可领取的预约，按取书截止时间从早到晚显示前五条。
        cursor.execute(
            """
            SELECT r.reservation_id, r.collect_deadline, t.title_id, t.title
            FROM reservation AS r JOIN title AS t USING (title_id)
            WHERE r.reader_id = %s AND r.status = 'ready' AND r.collect_deadline > NOW()
            ORDER BY r.collect_deadline, r.reservation_id LIMIT 5
            """, (reader_id,),
        )
        ready = cursor.fetchall()
    return {"summary": summary, "loans": loans, "ready": ready}
