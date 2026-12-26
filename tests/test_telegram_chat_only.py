"""The retired reporting web surface must not return accidentally."""
import ast
import unittest
from pathlib import Path
from flask import Flask
from api.routes import native_telegram

ROOT = Path(__file__).resolve().parents[1]
RETIRED = {"/telegram/report", "/api/telegram-report/case", "/api/telegram-report/submit"}

class TelegramChatOnlyTests(unittest.TestCase):
    def test_legacy_report_routes_removed(self):
        tree = ast.parse((ROOT / "api/server.py").read_text(encoding="utf-8-sig"))
        routes = {node.args[0].value for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"route","get","post","put","patch","delete"} and node.args and isinstance(node.args[0], ast.Constant)}
        self.assertFalse(routes & RETIRED)
        self.assertFalse((ROOT / "templates/telegram_report.html").exists())

    def test_native_media_preserved_and_report_routes_removed(self):
        app = Flask(__name__)
        native_telegram.register(app, None)
        routes = {rule.rule for rule in app.url_map.iter_rules()}
        self.assertFalse(routes & RETIRED)
        self.assertIn("/api/cases/<case_id>/media/<int:index>", routes)
        self.assertIn("/api/workspace/cases/<case_id>/telegram-media/<int:index>", routes)
        self.assertIn("/api/avatar/<int:tg_user_id>", routes)
        for path in RETIRED:
            self.assertEqual(app.test_client().get(path).status_code, 404)
        self.assertEqual(app.test_client().post("/api/telegram-report/submit").status_code, 404)
