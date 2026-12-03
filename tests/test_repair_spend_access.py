"""Verify financial reporting role checks against the current stored role."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")

from api import server
from api.routes import workspace_board


class RepairSpendAccessTests(unittest.TestCase):
    def test_roles_and_stale_session_permissions(self):
        client = server.app.test_client()
        url = "/api/workspace/repair-spend?period=month&date=2026-12-03"
        with patch.object(server, "_load_role_permissions", return_value={
            "developer": ["cases"], "super_admin": ["cases"], "agent": ["cases"]
        }), patch.object(server, "load_cases", return_value=[]) as load_cases:
            for role, expected in (("developer", 200), ("manager", 200), ("admin", 200),
                                   ("super_admin", 200), ("agent", 403)):
                with self.subTest(role=role):
                    with client.session_transaction() as sess:
                        sess["user"] = {"id": 123, "name": "Tester", "role": "developer"}
                    with patch.object(workspace_board, "get_user", return_value={
                        "id": 123, "name": "Tester", "role": role
                    }):
                        response = client.get(url)
                        self.assertEqual(response.status_code, expected)
                        if expected == 200:
                            self.assertEqual(response.get_json()["summary"]["total_cents"], 0)
            self.assertEqual(load_cases.call_count, 4)
