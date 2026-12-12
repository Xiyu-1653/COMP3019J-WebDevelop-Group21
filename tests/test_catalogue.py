"""Catalogue query tests against the shared MySQL database.

Requires a reachable MySQL database (``DATABASE_URL`` in ``.env``, or the
``DB_*`` environment variables). Run from the repo root:

    python -m unittest discover -s tests -v
"""

import os
import threading
import unittest

from pymysql.err import IntegrityError

from app.services import catalogue_queries as queries
from app.db import connect


def _database_configured():
    return bool(os.environ.get("DATABASE_URL")) or "DB_PASSWORD" in os.environ


@unittest.skipUnless(_database_configured(), "No database configured; set DATABASE_URL")
class CatalogueQueryTests(unittest.TestCase):
    def test_connection(self):
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT 1 AS one")
            self.assertEqual(cursor.fetchone()["one"], 1)

    def test_count_titles_matches_table(self):
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM title")
            expected = cursor.fetchone()["n"]
            self.assertEqual(queries.count_titles(cursor), expected)

    def test_get_all_titles_has_expected_shape(self):
        with connect() as connection, connection.cursor() as cursor:
            titles = queries.get_all_titles(cursor)
        self.assertIsInstance(titles, list)
        self.assertTrue(titles)
        for t in titles:
            for key in (
                "title_id", "isbn", "title", "author", "category",
                "available_copies", "total_copies",
            ):
                self.assertIn(key, t)
        # Newest first.
        created = [t["created_at"] for t in titles]
        self.assertEqual(created, sorted(created, reverse=True))

    def test_get_title(self):
        with connect() as connection, connection.cursor() as cursor:
            title = queries.get_title(cursor, 1)
        self.assertIsNotNone(title)
        self.assertEqual(title["title"], "Clean Code")
        self.assertEqual(title["author"], "Robert C. Martin")
        self.assertEqual(title["isbn"], "9780132350884")

    def test_get_title_missing_returns_none(self):
        with connect() as connection, connection.cursor() as cursor:
            self.assertIsNone(queries.get_title(cursor, 999999))

    def test_find_title_id_by_name(self):
        with connect() as connection, connection.cursor() as cursor:
            self.assertEqual(queries.find_title_id_by_name(cursor, "Clean Code"), 1)
            self.assertEqual(queries.find_title_id_by_name(cursor, "clean code"), 1)
            self.assertIsNone(queries.find_title_id_by_name(cursor, "No Such Title"))
            self.assertIsNone(queries.find_title_id_by_name(cursor, "   "))

    def test_get_copies_for_title(self):
        with connect() as connection, connection.cursor() as cursor:
            copies = queries.get_copies_for_title(cursor, 1)
        self.assertEqual(len(copies), 3)
        self.assertEqual(
            {c["barcode"] for c in copies},
            {"KB-0001", "KB-0002", "KB-0003"},
        )

    def test_count_available_copies(self):
        with connect() as connection, connection.cursor() as cursor:
            for title_id in (1, 4):
                cursor.execute(
                    "SELECT COUNT(*) AS n FROM copy "
                    "WHERE title_id = %s AND status = 'available'",
                    (title_id,),
                )
                expected = cursor.fetchone()["n"]
                self.assertEqual(
                    queries.count_available_copies(cursor, title_id),
                    expected,
                )

    def test_seed_covers_all_copy_statuses(self):
        with connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT DISTINCT status FROM copy")
            statuses = {row["status"] for row in cursor.fetchall()}
        self.assertSetEqual(
            statuses,
            {"available", "borrowed", "reserved", "damaged", "lost", "under_repair"},
        )

    def test_insert_copy_foreign_key_and_rollback(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO title (isbn, title, author, category) "
                    "VALUES ('0000000000000', 'Stage 1 Test Title', 'Test Author', 'Testing')"
                )
                title_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO copy (title_id, barcode, status, location) "
                    "VALUES (%s, 'KB-TEST-001', 'available', 'T-01-01')",
                    (title_id,),
                )

                copies = queries.get_copies_for_title(cursor, title_id)
                self.assertEqual(len(copies), 1)
                self.assertEqual(copies[0]["barcode"], "KB-TEST-001")
                self.assertEqual(queries.count_available_copies(cursor, title_id), 1)

                # Foreign key: a copy must reference an existing title.
                with self.assertRaises(IntegrityError):
                    cursor.execute(
                        "INSERT INTO copy (title_id, barcode, status) "
                        "VALUES (999999, 'KB-TEST-BAD', 'available')"
                    )
        finally:
            connection.rollback()
            connection.close()

    def test_get_categories_sorted_and_contains_computing(self):
        with connect() as connection, connection.cursor() as cursor:
            categories = queries.get_categories(cursor)
        self.assertIn("Computing", categories)
        self.assertEqual(categories, sorted(categories))

    def test_search_title_partial_match(self):
        with connect() as connection, connection.cursor() as cursor:
            rows = queries.search_titles(cursor, q="clean", field="title")
        self.assertTrue(rows)
        self.assertIn("Clean Code", {r["title"] for r in rows})

    def test_search_author_match(self):
        with connect() as connection, connection.cursor() as cursor:
            rows = queries.search_titles(cursor, q="austen", field="author")
        self.assertTrue(any("Pride and Prejudice" == r["title"] for r in rows))

    def test_search_isbn_ignores_hyphens(self):
        with connect() as connection, connection.cursor() as cursor:
            rows = queries.search_titles(cursor, q="978-0-13-235088-4", field="isbn")
        self.assertEqual([r["isbn"] for r in rows], ["9780132350884"])

    def test_search_all_field_matches_hyphenated_isbn(self):
        with connect() as connection, connection.cursor() as cursor:
            rows = queries.search_titles(cursor, q="978-0-13-235088-4", field="all")
        self.assertEqual([r["isbn"] for r in rows], ["9780132350884"])

    def test_search_combined_category_and_availability(self):
        with connect() as connection, connection.cursor() as cursor:
            rows = queries.search_titles(
                cursor, q="intelligence", field="all",
                category="Computing", available_only=True,
            )
        # AIMA has an available copy; the "all" search also hits author Russell.
        self.assertTrue(any("Modern Approach" in r["title"] for r in rows))
        self.assertTrue(all(r["category"] == "Computing" for r in rows))
        self.assertTrue(all(r["available_copies"] > 0 for r in rows))

    def test_availability_filter_excludes_titles_without_available_copy(self):
        with connect() as connection, connection.cursor() as cursor:
            all_rows = queries.search_titles(cursor, category="Computing", limit=1000)
            avail_rows = queries.search_titles(
                cursor, category="Computing", available_only=True, limit=1000,
            )
        all_ids = {r["title_id"] for r in all_rows}
        avail_ids = {r["title_id"] for r in avail_rows}
        self.assertLess(len(avail_ids), len(all_ids))
        self.assertTrue(avail_ids.issubset(all_ids))

    def test_count_titles_matching_agrees_with_search(self):
        with connect() as connection, connection.cursor() as cursor:
            total = queries.count_titles_matching(cursor, category="History")
            rows = queries.search_titles(cursor, category="History", limit=1000)
        self.assertEqual(total, len(rows))

    def test_recently_added_newest_first(self):
        with connect() as connection, connection.cursor() as cursor:
            rows = queries.get_recently_added(cursor, limit=6)
        self.assertEqual(len(rows), 6)
        created = [r["created_at"] for r in rows]
        self.assertEqual(created, sorted(created, reverse=True))

    def test_frequently_borrowed_counts_loans(self):
        with connect() as connection, connection.cursor() as cursor:
            rows = queries.get_frequently_borrowed(cursor, limit=10)
            cursor.execute(
                """
                SELECT t.title, COUNT(*) AS borrow_count
                FROM loan AS l
                JOIN copy AS c USING (copy_id)
                JOIN title AS t USING (title_id)
                GROUP BY t.title_id, t.title
                ORDER BY borrow_count DESC, t.title_id
                LIMIT 10
                """
            )
            expected = cursor.fetchall()
        self.assertTrue(rows)
        self.assertEqual(rows[0]["title"], expected[0]["title"])
        self.assertEqual(rows[0]["borrow_count"], expected[0]["borrow_count"])
        counts = [r["borrow_count"] for r in rows]
        self.assertEqual(counts, sorted(counts, reverse=True))


@unittest.skipUnless(_database_configured(), "No database configured; set DATABASE_URL")
class CatalogueWriteTests(unittest.TestCase):
    def test_create_title_and_reject_duplicate_isbn(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                new_id = queries.create_title(
                    cursor, isbn="1111111111111", title="Write Test Book",
                    author="Tester", category="Testing",
                )
                self.assertTrue(new_id)
                with self.assertRaisesRegex(queries.CatalogueError, "ISBN"):
                    queries.create_title(
                        cursor, isbn="1111111111111", title="Dup",
                        author="X", category="Y",
                    )
        finally:
            connection.rollback()
            connection.close()

    def test_create_title_requires_fields(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                with self.assertRaisesRegex(queries.CatalogueError, "required"):
                    queries.create_title(
                        cursor, isbn="", title="T", author="A", category="C"
                    )
        finally:
            connection.rollback()
            connection.close()

    def test_create_title_normalises_isbn(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                new_id = queries.create_title(
                    cursor, isbn="978-9-99-999999-9", title="Hyphen Test",
                    author="A", category="C",
                )
                cursor.execute("SELECT isbn FROM title WHERE title_id = %s", (new_id,))
                self.assertEqual(cursor.fetchone()["isbn"], "9789999999999")
                # A hyphen-variant of an existing ISBN is rejected as a duplicate.
                with self.assertRaisesRegex(queries.CatalogueError, "ISBN"):
                    queries.create_title(
                        cursor, isbn="978-0-13-235088-4", title="Dup",
                        author="X", category="Y",
                    )
        finally:
            connection.rollback()
            connection.close()

    def test_update_title_and_reject_duplicate_isbn(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                queries.update_title(
                    cursor, 1, isbn="9780132350884", title="Clean Code (2e)",
                    author="Robert C. Martin", category="Computing",
                )
                cursor.execute("SELECT title FROM title WHERE title_id = 1")
                self.assertEqual(cursor.fetchone()["title"], "Clean Code (2e)")
                with self.assertRaisesRegex(queries.CatalogueError, "ISBN"):
                    queries.update_title(
                        cursor, 1, isbn="9780262033848", title="X",
                        author="Y", category="Z",
                    )
        finally:
            connection.rollback()
            connection.close()

    def test_create_copy_validation(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                copy_id = queries.create_copy(
                    cursor, title_id=1, barcode="KB-TEST-999",
                    status="available", location="T-99",
                )
                self.assertTrue(copy_id)
                with self.assertRaisesRegex(queries.CatalogueError, "barcode"):
                    queries.create_copy(cursor, title_id=1, barcode="KB-TEST-999")
                with self.assertRaisesRegex(queries.CatalogueError, "title"):
                    queries.create_copy(cursor, title_id=999999, barcode="KB-TEST-998")
                with self.assertRaisesRegex(queries.CatalogueError, "status"):
                    queries.create_copy(
                        cursor, title_id=1, barcode="KB-TEST-997", status="borrowed"
                    )
        finally:
            connection.rollback()
            connection.close()

    def test_update_copy_status_transitions(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                # Copy 1 (KB-0001) is available in the seed.
                queries.update_copy_status(cursor, 1, "damaged")
                cursor.execute("SELECT status, location FROM copy WHERE copy_id = 1")
                row = cursor.fetchone()
                self.assertEqual(row["status"], "damaged")
                self.assertEqual(row["location"], "Repair room")

                queries.update_copy_status(cursor, 1, "available")
                cursor.execute("SELECT status FROM copy WHERE copy_id = 1")
                self.assertEqual(cursor.fetchone()["status"], "available")

                # A borrowed copy (copy 2) must not be changed from inventory.
                with self.assertRaisesRegex(queries.CatalogueError, "loan or reserved"):
                    queries.update_copy_status(cursor, 2, "lost")

                with self.assertRaisesRegex(queries.CatalogueError, "status"):
                    queries.update_copy_status(cursor, 1, "borrowed")
        finally:
            connection.rollback()
            connection.close()

    def test_create_copy_auto_generates_barcode(self):
        connection = connect()
        try:
            with connection.cursor() as cursor:
                copy_id = queries.create_copy(cursor, title_id=1, barcode="")
                cursor.execute(
                    "SELECT barcode FROM copy WHERE copy_id = %s", (copy_id,)
                )
                self.assertRegex(cursor.fetchone()["barcode"], r"^KB-\d{4,}$")
        finally:
            connection.rollback()
            connection.close()

    def test_concurrent_same_barcode_one_succeeds_one_fails(self):
        """Two admins entering the same barcode at once: the DB unique key,
        not the app-level pre-check, is what stops the duplicate."""
        barcode = "KB-RACE-001"
        connection_a = connect()
        connection_b = connect()
        ready = threading.Event()
        outcome = {}

        def insert_from_admin_b():
            try:
                with connection_b.cursor() as cursor:
                    # The app pre-check sees no committed row, so it passes.
                    cursor.execute(
                        "SELECT 1 FROM copy WHERE barcode = %s LIMIT 1", (barcode,)
                    )
                    outcome["precheck_saw_row"] = cursor.fetchone() is not None
                    ready.set()
                    cursor.execute(
                        "INSERT INTO copy (title_id, barcode, status) "
                        "VALUES (1, %s, 'available')",
                        (barcode,),
                    )
                connection_b.commit()
                outcome["committed"] = True
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        try:
            # Admin A inserts the barcode but has not committed yet.
            with connection_a.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO copy (title_id, barcode, status) "
                    "VALUES (1, %s, 'available')",
                    (barcode,),
                )

            thread = threading.Thread(target=insert_from_admin_b)
            thread.start()
            self.assertTrue(ready.wait(timeout=10), "admin B never reached its pre-check")
            connection_a.commit()  # make admin A's row visible / release the lock
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "admin B did not finish")
            self.assertFalse(outcome.get("precheck_saw_row"), "pre-check must not see the uncommitted row")
            self.assertNotIn("committed", outcome, "both inserts must not succeed")
            self.assertIsInstance(outcome.get("error"), IntegrityError)
        finally:
            # Roll back any uncommitted work, then remove the row admin A
            # committed so the shared test database is left unchanged.
            connection_a.rollback()
            connection_b.rollback()
            try:
                with connection_a.cursor() as cursor:
                    cursor.execute("DELETE FROM copy WHERE barcode = %s", (barcode,))
                connection_a.commit()
            except Exception:
                connection_a.rollback()
            finally:
                connection_a.close()
                connection_b.close()

    def test_concurrent_copy_status_updates_are_serialised(self):
        """Two admins updating the same copy at once: the FOR UPDATE row lock
        serialises them so the last writer wins without a lost update."""
        conn_a = connect()
        conn_b = connect()
        ready = threading.Event()
        outcome = {}

        def update_from_admin_b():
            try:
                with conn_b.cursor() as cursor:
                    ready.set()
                    queries.update_copy_status(cursor, 1, "lost")
                conn_b.commit()
                outcome["committed"] = True
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        try:
            # Remember copy 1's original state so we can restore it afterwards.
            with conn_a.cursor() as cursor:
                cursor.execute("SELECT status, location FROM copy WHERE copy_id = 1")
                original = cursor.fetchone()

            with conn_a.cursor() as cursor:
                queries.update_copy_status(cursor, 1, "damaged")

            thread = threading.Thread(target=update_from_admin_b)
            thread.start()
            self.assertTrue(ready.wait(timeout=10), "admin B never started")
            conn_a.commit()  # release the row lock / make admin A's update visible
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "admin B did not finish")
            self.assertNotIn("error", outcome, outcome.get("error"))
            self.assertTrue(outcome.get("committed"), "admin B's update should also succeed")

            with conn_a.cursor() as cursor:
                cursor.execute("SELECT status FROM copy WHERE copy_id = 1")
                self.assertEqual(cursor.fetchone()["status"], "lost")
        finally:
            conn_a.rollback()
            conn_b.rollback()
            try:
                with conn_a.cursor() as cursor:
                    cursor.execute(
                        "UPDATE copy SET status = %s, location = %s WHERE copy_id = 1",
                        (original["status"], original["location"]),
                    )
                conn_a.commit()
            except Exception:
                conn_a.rollback()
            finally:
                conn_a.close()
                conn_b.close()
