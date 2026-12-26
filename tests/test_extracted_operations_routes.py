"""Exercise extracted routes against isolated Flask apps and mocked storage."""
from datetime import datetime, timezone
from pathlib import Path
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flask import Flask
from api.routes import bot_operations, knowledge_notes, my_reports, operational_intelligence, support


class ExtractedRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.app = Flask(__name__)
        self.app.secret_key = "isolated-test-only"
        self.app.testing = True
        self.cases = [
            {"id": "a", "unit_number": "11", "issue_text": "brake chamber leak"},
            {"id": "b", "unit_number": "11", "issue_text": "brake chamber"},
        ]
        self.now = lambda: datetime(2026, 12, 10, tzinfo=timezone.utc)
        operational_intelligence.register(self.app, self.app.logger, lambda: self.cases,
                                          str, lambda case: case)
        knowledge_notes.register(self.app, lambda: self.root,
                                 lambda: self.root / "knowledge_notes.json", self.now)
        bot_operations.register(self.app, lambda: self.root, lambda role: role, lambda case: case)
        support.register(self.app, self.app.logger, lambda: self.root, lambda role: role,
                         lambda: [], lambda: False, lambda *a, **kw: None, lambda: "")
        my_reports.register(self.app, lambda: None, lambda: None, lambda role: role, self.app.logger)
        self.client = self.app.test_client()

    def login(self):
        with self.client.session_transaction() as session:
            session["user"] = {"id": 1, "name": "Test Agent", "role": "agent"}
            session["workspace_csrf"] = "test-csrf"

    def test_routes_preserve_endpoint_names_and_anonymous_denial(self):
        for path, endpoint in [
            ("/api/recurring_problems", "api_recurring_problems"),
            ("/api/similar_cases", "api_similar_cases"),
            ("/api/part_cases", "api_part_cases"),
            ("/api/knowledge_notes", "api_knowledge_notes"),
            ("/api/bot/health", "api_bot_health"),
            ("/api/agents/1/cases", "api_agent_cases_fast"),
            ("/api/dashboard/releases", "api_dashboard_release_notes"),
            ("/api/bot/feedback/mine", "api_bot_feedback_mine"),
        ]:
            self.assertIn(endpoint, self.app.view_functions)
            self.assertEqual(self.client.get(path).status_code, 401, path)

    def test_case_search_and_agent_access(self):
        self.login()
        response = self.client.get("/api/similar_cases?id=a")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["items"][0]["case"]["id"], "b")
        self.assertEqual(self.client.get("/api/agents/2/cases").status_code, 403)

    def test_knowledge_round_trip_and_invalid_payload(self):
        self.login()
        self.assertEqual(self.client.post("/api/knowledge_notes", json=[]).status_code, 400)
        created = self.client.post("/api/knowledge_notes", json={"note": "test", "part": "brake"})
        self.assertEqual(created.status_code, 201)
        ident = created.json["id"]
        self.assertEqual(self.client.get("/api/knowledge_notes?part=brake").json["items"][0]["id"], ident)
        self.assertEqual(self.client.put("/api/knowledge_notes/" + ident, json={"note": "edited"}).json["note"], "edited")
        self.assertEqual(self.client.delete("/api/knowledge_notes/" + ident).status_code, 200)
        self.assertEqual(self.client.get("/api/knowledge_notes").json["items"], [])

    def test_support_role_and_csrf(self):
        self.login()
        with patch("backend.storage.user_store.get_user", return_value={"id": 1, "role": "agent"}):
            self.assertEqual(self.client.post("/api/dashboard/releases", json={}).status_code, 403)
            self.assertEqual(self.client.post("/api/dashboard/releases", json={},
                headers={"X-Workspace-CSRF": "test-csrf"}).status_code, 403)
            self.assertEqual(self.client.post("/api/dashboard/support-insights", json={}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
