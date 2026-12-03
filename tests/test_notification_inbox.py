import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
from api import server
from backend.storage import db
from backend.database.repositories.notifications import NotificationRepository


class NotificationInboxTests(unittest.TestCase):
    def test_read_and_delete_are_persistent_and_account_scoped(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                server._notification_service, "repository", NotificationRepository(db, Path(tmp))):
            with db.write_tx(Path(tmp)) as conn:
                for nid, uid in (("a", "101"), ("b", "101"), ("other", "102")):
                    item = {"id": nid, "user": uid, "kind": "case_priority", "seen": False}
                    conn.execute("INSERT INTO notifications(id,user_key,created_at,seen,data_json) VALUES(?,?,?,?,?)",
                                 (nid, uid, "2026-12-03", 0, json.dumps(item)))
            client = server.app.test_client()
            with client.session_transaction() as sess:
                sess["user"] = {"id": 101, "role": "developer"}
                sess["workspace_csrf"] = "test-token"
            headers = {"X-Workspace-CSRF": "test-token"}
            self.assertEqual(client.post("/api/notifications/a/seen", headers=headers).status_code, 200)
            self.assertEqual(client.post("/api/notifications/seen-all", headers=headers).status_code, 200)
            self.assertEqual(client.delete("/api/notifications").status_code, 403)
            self.assertEqual(client.delete("/api/notifications/other", headers=headers).get_json()["deleted"], 0)
            self.assertEqual(client.delete("/api/notifications/a", headers=headers).get_json()["deleted"], 1)
            self.assertEqual(client.delete("/api/notifications", headers=headers).get_json()["deleted"], 1)
            with db.read_conn(Path(tmp)) as conn:
                rows = conn.execute("SELECT id,seen FROM notifications").fetchall()
                self.assertEqual([(r["id"], r["seen"]) for r in rows], [("other", 0)])
