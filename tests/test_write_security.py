"""Security boundaries for reservation and catalogue writes.

These assertions describe the required server-side rule: a missing or wrong
CSRF token must not reach the database. They are not weakened when the route
currently skips the check.
"""

import unittest
from unittest.mock import patch

from app import create_app


RESERVATION_WRITES = (
    "/title/3/reserve",
    "/reservations/cancel",
    "/reservations/8/cancel",
)
CATALOGUE_WRITES = (
    "/titles",
    "/titles/3",
    "/copies",
    "/copies/3/status",
)


class WriteSecurityTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="write-security")
        self.app.logger.disabled = True
        self.client = self.app.test_client()
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)

    def sign_in(self, role, user_id=2):
        with self.client.session_transaction() as session:
            session.update(
                user_id=user_id,
                username="ada",
                role=role,
                reader_category="undergraduate" if role == "reader" else None,
                _account_csrf="good-token",
            )

    def post(self, path, token="good-token", **extra):
        data = dict(extra)
        if token is not None:
            data["csrf_token"] = token
        return self.client.post(path, data=data)

    def test_anonymous_reservation_and_catalogue_writes_do_not_load_services(self):
        cases = (
            ("app.blueprints.reservations.load_reservations", RESERVATION_WRITES),
            ("app.blueprints.catalogue.load_catalogue", CATALOGUE_WRITES),
        )
        for target, paths in cases:
            for path in paths:
                with self.subTest(path=path), patch(target) as loader:
                    response = self.client.post(path, data={"reader_id": "9", "user_id": "9"})
                self.assertEqual(response.status_code, 302)
                loader.assert_not_called()

    def test_wrong_role_does_not_load_the_write_service(self):
        self.sign_in("librarian")
        with patch("app.blueprints.reservations.load_reservations") as loader:
            response = self.post("/title/3/reserve", reader_id="9")
        self.assertEqual(response.status_code, 302)
        loader.assert_not_called()
        self.sign_in("reader")
        with patch("app.blueprints.catalogue.load_catalogue") as loader:
            response = self.post("/titles", isbn="1", title="T", author="A", category="C", user_id="9")
        self.assertEqual(response.status_code, 302)
        loader.assert_not_called()

    def test_reservation_writes_reject_missing_or_wrong_csrf_before_the_database(self):
        self.sign_in("reader", user_id=4)
        for path in RESERVATION_WRITES:
            for token in (None, "wrong-token"):
                with self.subTest(path=path, token=token), \
                        patch("app.blueprints.reservations.load_reservations") as loader:
                    response = self.post(path, token=token, reservation_ids="8", reader_id="99")
                self.assertEqual(response.status_code, 400)
                loader.assert_not_called()

    def test_catalogue_writes_reject_missing_or_wrong_csrf_before_the_database(self):
        self.sign_in("librarian", user_id=7)
        for path in CATALOGUE_WRITES:
            for token in (None, "wrong-token"):
                with self.subTest(path=path, token=token), \
                        patch("app.blueprints.catalogue.load_catalogue") as loader:
                    response = self.post(
                        path, token=token, isbn="9780000000000", title="T",
                        author="A", category="C", status="lost", librarian_id="99",
                    )
                self.assertEqual(response.status_code, 400)
                loader.assert_not_called()

    def test_valid_csrf_still_uses_the_session_reader_not_a_submitted_id(self):
        self.sign_in("reader", user_id=4)
        connection = _connection()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [{"1": 1}, None, None, {"status": "waiting"}]
        queue = _queue()
        with patch(
            "app.blueprints.reservations.load_reservations",
            return_value={
                "connect": lambda: connection,
                "queue": queue,
                "allocation": _queue(),
            },
        ):
            response = self.post("/title/3/reserve", reader_id="99", user_id="99")
        self.assertEqual(response.status_code, 302)
        queue.create_reservation.assert_called_once()
        self.assertEqual(queue.create_reservation.call_args.args[1:], (4, 3))


def _connection():
    from unittest.mock import MagicMock
    connection = MagicMock()
    connection.__enter__.return_value = connection
    return connection


def _queue():
    from unittest.mock import MagicMock
    queue = MagicMock()
    queue.create_reservation.return_value = 1
    return queue
