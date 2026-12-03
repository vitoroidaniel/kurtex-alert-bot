import ast
import logging
import unittest
from pathlib import Path
from unittest.mock import Mock
from flask import Flask, session
from api.routes.notifications import register_notification_routes
from backend.domains.notifications import NotificationService
from backend.domains.reporting import compute_report_data

ROOT = Path(__file__).resolve().parents[1]


class DomainBoundaryTests(unittest.TestCase):
    def test_no_server_import_in_new_modules(self):
        for path in ("api/routes/support.py", "api/routes/reports.py", "api/routes/notifications.py",
                     "backend/domains/reporting.py", "backend/domains/notifications.py",
                     "backend/database/repositories/notifications.py"):
            tree = ast.parse((ROOT / path).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertNotIn("api.server", [item.name for item in node.names])
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "api.server")

    def test_notification_visibility_and_user_scoping(self):
        repo = Mock()
        repo.inbox.return_value = [
            {"kind":"ai", "seen":False}, {"kind":"issue_reply", "seen":False},
            {"kind":"issue_status", "seen":True}]
        service = NotificationService(repo, logging.getLogger(__name__))
        app = Flask(__name__)
        app.secret_key = "test"
        register_notification_routes(app, service=service, user_key=lambda: str(session["user"]["id"]),
                                     is_trainer=lambda: False, csrf_error=lambda: None)
        client = app.test_client()
        self.assertEqual(client.get("/api/notifications").status_code, 401)
        with client.session_transaction() as sess:
            sess["user"] = {"id":7}
        self.assertEqual(client.get("/api/notifications").get_json(),
                         {"items":repo.inbox.return_value[1:], "unseen":1})
        self.assertEqual(client.post("/api/notifications/x/seen").status_code,200)
        repo.mark_seen.assert_called_once_with("7","x")
        repo.delete.return_value = 1
        self.assertEqual(client.delete("/api/notifications/x").get_json(),{"ok":True,"deleted":1})
        repo.delete.assert_called_once_with("7","x")

    def test_report_validation_precedes_loading(self):
        load = Mock(side_effect=AssertionError("must not load"))
        data, error = compute_report_data("custom", "bad", "2026-12-03",
            load_cases=load, today_str=lambda: "2026-12-03", week_start_str=lambda: "",
            month_start_str=lambda: "", valid_date=lambda _:False, case_local_date=lambda _:"",
            top_units_for=lambda *_:[], fmt_secs=str, serialize_case=lambda x:x)
        self.assertIsNone(data)
        self.assertEqual(error[1],400)
        load.assert_not_called()
