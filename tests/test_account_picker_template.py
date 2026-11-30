"""Template contracts for account picker states, without Telegram network access."""
import unittest
from pathlib import Path
from flask import Flask, render_template

ROOT = Path(__file__).resolve().parents[1]

class AccountPickerTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, template_folder=str(ROOT / "templates"))
        self.app.add_url_rule("/login", "login", lambda: "")
        self.accounts = [{"id": 123, "name": "Test Agent", "username": "agent"}, {"id": 456, "name": "Test Manager", "username": "manager"}]

    def render(self, view, selected=None, method="", accounts=None):
        with self.app.test_request_context("/login"):
            return render_template("telegram_login.html", view=view, selected=selected, method=method,
                                   accounts=self.accounts if accounts is None else accounts, csrf="test-csrf",
                                   error=None, bot_username="test_bot")

    def test_profiles_visible_without_code_form(self):
        html = self.render("choose")
        self.assertIn("Test Agent", html)
        self.assertIn("Test Manager", html)
        self.assertIn("account=123", html)
        self.assertIn("/auth/forget-account", html)
        self.assertNotIn('id="account-code"', html)
        self.assertNotIn('id="remember-me"', html)
        self.assertNotIn("Continue with Telegram", html)
        self.assertIn('id="manageAccounts"', html)

    def test_trusted_profile_uses_post_not_code(self):
        account = dict(self.accounts[0], trusted=True)
        html = self.render("choose", accounts=[account])
        self.assertIn('action="/auth/remembered"', html)
        self.assertIn('name="account" value="123"', html)
        self.assertNotIn("account=123", html)

    def test_selected_profile_requires_code_and_remember_below_input(self):
        html = self.render("verify", self.accounts[0], "code")
        self.assertIn('name="account" value="123"', html)
        self.assertLess(html.index('id="account-code"'), html.index('id="remember-me"'))
        self.assertNotIn("telegram-widget.js", html)

    def test_new_profile_telegram_and_empty_state(self):
        self.assertIn("No saved accounts", self.render("choose", accounts=[]))
        html = self.render("new", method="telegram", accounts=[])
        self.assertIn("telegram-widget.js", html)
        self.assertIn('class="telegram-frame"', html)
        self.assertIn("js/auth/account-picker.js", html)
        self.assertLess(html.index('id="remember-me"'), html.index("Sign in with a code instead"))

    def test_primary_telegram_remains_available_with_saved_accounts(self):
        html = self.render("new", method="telegram")
        self.assertIn("telegram-widget.js", html)
        self.assertIn('action="/auth/telegram"', html)
        self.assertIn("Use another account", html)
        self.assertIn("2 saved", html)
        self.assertNotIn('id="account-code"', html)

    def test_login_view_routing(self):
        from backend.web_login_flow import select_login_view
        self.assertEqual(select_login_view(self.accounts), ("new", "telegram", None))
        self.assertEqual(select_login_view(self.accounts, "new"), ("new", "telegram", None))
        self.assertEqual(select_login_view(self.accounts, "new", "code"), ("new", "code", None))
        self.assertEqual(select_login_view(self.accounts, switch=True), ("choose", "", None))
        self.assertEqual(select_login_view(self.accounts, "123"), ("verify", "code", self.accounts[0]))
        self.assertEqual(select_login_view([], switch=True), ("choose", "", None))
        self.assertEqual(select_login_view([], "new"), ("new", "telegram", None))
