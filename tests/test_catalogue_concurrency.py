"""Real MySQL races for catalogue inventory. Skipped without a dedicated test database."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pymysql

from app.services.catalogue_queries import CatalogueError, create_copy, create_title
from app.db import connect
from tests.mysql_guard import activate_test_database, selected


# 让每个动作在各自线程里同时执行，返回结果或异常。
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
class CatalogueConcurrencyTests(unittest.TestCase):
    @classmethod
    # 测试类开始前切换到专用测试库。
    def setUpClass(cls):
        cls._restore_database = activate_test_database(
            "RUN_CIRCULATION_DB_TESTS", "CIRCULATION_TEST_DATABASE_URL"
        )

    @classmethod
    # 测试类结束后恢复原数据库。
    def tearDownClass(cls):
        cls._restore_database()

    # 给每个测试生成唯一 token 并登记清理。
    def setUp(self):
        self.token = uuid4().hex[:12]
        self.titles = []
        self.addCleanup(self.cleanup)

    # 删除本测试创建的数据行。
    def cleanup(self):
        with connect() as connection, connection.cursor() as cursor:
            for title_id in self.titles:
                cursor.execute("DELETE FROM copy WHERE title_id = %s", (title_id,))
                cursor.execute("DELETE FROM title WHERE title_id = %s", (title_id,))
            cursor.execute("DELETE FROM title WHERE isbn LIKE %s", (self.token + "%",))
            connection.commit()

    # 测试两个馆员并发创建同一 ISBN，恰好一个成功。
    def test_two_librarians_cannot_create_the_same_isbn(self):
        isbn = f"{self.token}isbn"[:20]

        def add():
            with connect() as connection, connection.cursor() as cursor:
                try:
                    title_id = create_title(
                        cursor, isbn=isbn, title="Race", author="Test", category="Test",
                    )
                    connection.commit()
                    return title_id
                except (CatalogueError, pymysql.err.IntegrityError):
                    connection.rollback()
                    raise

        results = _race([add, add])
        created = [item for item in results if isinstance(item, int)]
        rejected = [item for item in results if isinstance(item, CatalogueError)]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(rejected), 1, results)
        self.titles.extend(created)
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM title WHERE isbn = %s", (isbn,))
            self.assertEqual(cursor.fetchone()["n"], 1)

    # 测试并发创建的副本即使条码留空，自动条码也不重号。
    def test_automatic_barcodes_stay_unique(self):
        with connect() as connection, connection.cursor() as cursor:
            title_id = create_title(
                cursor, isbn=f"{self.token}bc"[:20], title="Barcodes", author="Test", category="Test",
            )
            connection.commit()
        self.titles.append(title_id)

        def add():
            with connect() as connection, connection.cursor() as cursor:
                try:
                    copy_id = create_copy(cursor, title_id=title_id, barcode="")
                    connection.commit()
                    return copy_id
                except (CatalogueError, pymysql.err.IntegrityError) as exc:
                    connection.rollback()
                    if isinstance(exc, pymysql.err.IntegrityError):
                        raise AssertionError("Barcode race leaked a raw database error") from exc
                    raise

        results = _race([add, add])
        self.assertTrue(all(isinstance(item, int) or isinstance(item, CatalogueError) for item in results), results)
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT barcode, COUNT(*) AS n FROM copy WHERE title_id = %s GROUP BY barcode",
                (title_id,),
            )
            groups = cursor.fetchall()
        self.assertTrue(all(row["n"] == 1 for row in groups))
        self.assertEqual(len(groups), sum(isinstance(item, int) for item in results))

    # 测试两个馆员并发注册同一条码，恰好一个成功。
    def test_two_librarians_cannot_register_the_same_barcode(self):
        barcode = f"DUP-{self.token}"[:32]
        with connect() as connection, connection.cursor() as cursor:
            title_id = create_title(
                cursor, isbn=f"{self.token}dup"[:20], title="Duplicate", author="Test", category="Test",
            )
            connection.commit()
        self.titles.append(title_id)

        def add():
            with connect() as connection, connection.cursor() as cursor:
                try:
                    copy_id = create_copy(cursor, title_id=title_id, barcode=barcode)
                    connection.commit()
                    return copy_id
                except CatalogueError:
                    connection.rollback()
                    raise

        results = _race([add, add])
        self.assertEqual(sum(isinstance(item, int) for item in results), 1)
        self.assertEqual(sum(isinstance(item, CatalogueError) for item in results), 1)
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM copy WHERE barcode = %s", (barcode,))
            self.assertEqual(cursor.fetchone()["n"], 1)
