"""Navigation structure for readers and librarians. No database writes."""

import unittest
from unittest.mock import patch

from app import create_app


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="ui-test")
        self.app.logger.disabled = True
        self.client = self.app.test_client()
        guard = patch("pymysql.connect", side_effect=AssertionError("No real database"))
        guard.start()
        self.addCleanup(guard.stop)

    def sign_in(self, role):
        with self.client.session_transaction() as session:
            session.update(
                user_id=2, username="ada", role=role,
                reader_category="undergraduate" if role == "reader" else None,
                _account_csrf="csrf",
            )

    def test_reader_header_has_three_modules_and_account_sidebar(self):
        self.sign_in("reader")
        with patch("app.blueprints.auth.unread_count", return_value=0), \
             patch("app.blueprints.account.load_reader_dashboard", return_value=None):
            page = self.client.get("/my").get_data(as_text=True)
        for label in ("Catalogue", "My Library", "Self-service", "Overview", "My Loans",
                      "My Reservations", "Fee History", "My Reviews", "Notices", "Account Settings"):
            self.assertIn(label, page)
        self.assertNotIn("Reservation Management", page)
        self.assertIn('action="/logout"', page)
        self.assertIn('name="csrf_token"', page)
        self.assertIn('aria-current="page"', page)

    def test_librarian_header_uses_management_and_hides_reader_notices(self):
        self.sign_in("librarian")
        with patch("app.blueprints.auth.unread_count") as unread, \
             patch("app.blueprints.desk.load_circulation", return_value=None):
            page = self.client.get("/desk").get_data(as_text=True)
        unread.assert_not_called()
        for label in ("Catalogue", "Management", "Circulation Desk", "Overdue &amp; Fees",
                      "Inventory", "Reservation Management", "Account Settings"):
            self.assertIn(label, page)
        self.assertNotIn("My Reviews", page)
        self.assertNotIn("notice-bell", page)
        self.assertNotIn("Self-service", page)
