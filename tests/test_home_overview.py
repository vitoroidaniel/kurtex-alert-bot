"""Home counts what the Live Board shows, lane by lane, and lists what needs someone."""
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from tests import signed_in  # noqa: F401
from api import server
from backend.storage import board_order, case_store, db, preference_store, user_store


class HomeOverview(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        for target in (case_store, preference_store, user_store):
            self.enterContext(patch.object(target, "_storage_dir", return_value=self.dir))
        self.enterContext(patch.object(server, "DATA_DIR", self.dir))
        self.now = server.chicago_now()
        self.cases = []
        self.enterContext(patch.object(server, "load_cases", lambda: [dict(c) for c in self.cases]))
        with db.write_tx(self.dir) as conn:
            conn.execute("INSERT INTO users(id,name,role) VALUES(7,'Alex','agent')")
        board_order.add_custom_lane("Done", 1, data_dir=self.dir)
        self.done = board_order.read_custom_lanes(self.dir)[0]["id"]
        self.pages = ["home", "cases", "kurtex_intelligence"]
        self.enterContext(patch.object(server, "_current_allowed_pages", lambda: self.pages))
        self.version = 0

    def case(self, n, hours=2, **fields):
        at = (self.now - timedelta(hours=hours)).isoformat()
        self.cases.append({"id": f"C{n}", "status": "reported", "reported_at": at, "opened_at": at, "updated_at": at, "agent_id": 7, "agent_name": "Al",
                           "unit_number": str(n), "issue_text": "Flat tire", "report_data": {"unit": n}, "priority": "normal", **fields})

    def ask(self, query=""):
        self.version += 1
        with db.write_tx(self.dir) as conn:
            db.bump_version(conn, "cases_version")
        client = server.app.test_client()
        with client.session_transaction() as s:
            s["user"] = {"id": 7, "role": "agent"}
        return client.get("/api/home/overview" + query)

    def test_lanes_match_the_board(self):
        self.case(1)
        self.case(2, board_stage="at_yard")
        self.case(3, board_stage=self.done)
        self.case(4, agent_id=None, agent_name="")
        self.case(5, board_stage="test")
        self.case(6, board_hidden=True)
        self.case(7, status="done", closed_at=self.now.isoformat())
        board = self.ask().get_json()["board"]
        self.assertEqual((board["open"], board["done"], board["unassigned"]), (3, 1, 1))
        counts = {lane["id"]: lane["count"] for lane in board["lanes"]}
        self.assertEqual((counts["agents"], counts["at_yard"], counts["unassigned"], counts["dealer_shop"]), (1, 1, 1, 0))
        self.assertNotIn(self.done, counts)

    def test_attention_starts_with_this_week(self):
        self.case(1, hours=24 * 60, priority="high")
        self.case(2, hours=5, agent_id=None, agent_name="")
        self.case(3, hours=3, priority="high")
        self.case(4, hours=30)
        self.case(5, hours=30, board_stage="at_yard")
        self.case(6, hours=1, priority="high", board_stage=self.done)
        found = self.ask().get_json()["attention"]
        self.assertEqual([i["id"] for i in found["items"]], ["C3", "C2", "C4", "C1"])
        self.assertEqual([i["reason"] for i in found["items"]], ["High priority", "Nobody has it", "No news for a day", "High priority"])
        self.assertEqual((found["total"], found["week"], found["items"][0]["agent"], found["items"][1]["agent"]), (4, 3, "Alex", ""))

    def test_week_and_findings_are_counted(self):
        for n in range(4):
            self.case(10 + n, hours=20 * n + 1)
        self.case(20, hours=24 * 9, status="done", closed_at=self.now.isoformat())
        self.case(30, hours=24 * 3, unit_number="R5", status="done", closed_at=self.now.isoformat())
        self.case(31, hours=1, unit_number="R5")
        data = self.ask().get_json()
        self.assertEqual((data["week"]["reported"], data["week"]["resolved"], data["week"]["before"]["reported"], len(data["week"]["days"])), (6, 1, 1, 7))
        self.assertEqual(data["closed_today"], 2)
        self.assertEqual(sum(d["reported"] for d in data["week"]["days"]), 6)
        texts = {f["kind"]: f for f in data["findings"]}
        self.assertEqual(texts["again"]["case_id"], "C31")
        self.assertIn("3 days later", texts["again"]["text"])
        self.assertIn("7 cases in the last 14 days", texts["rising"]["text"])

    def test_case_list_filters(self):
        self.case(1)
        self.case(2, status="assigned", issue_text="Coolant leak at the lower hose", report_data=None)
        self.case(3, status="missed")
        self.case(4, status="open", issue_category="Brakes & Air System")
        self.ask()
        client = server.app.test_client()
        with client.session_transaction() as s:
            s["user"] = {"id": 7, "role": "agent"}
        ids = lambda query: sorted(c["full_id"] for c in client.get("/api/cases?filter=all&lite=1&" + query).get_json()["cases"])
        self.assertEqual(ids("hide=missed"), ["C1", "C2", "C4"])
        self.assertEqual(ids("status=open"), ["C2", "C4"])
        self.assertEqual(ids("category=Brakes%20%26%20Air%20System"), ["C4"])
        self.assertEqual(ids("category=Coolant%20%26%20Cooling"), ["C2"])
        self.assertIn("Tires & Wheel End", client.get("/api/cases/categories").get_json()["categories"])

    def test_access_and_unchanged(self):
        self.case(1)
        first = self.ask().get_json()
        client = server.app.test_client()
        with client.session_transaction() as s:
            s["user"] = {"id": 7, "role": "agent"}
        self.assertEqual(client.get("/api/home/overview?since=" + first["version"]).get_json(), {"unchanged": True, "version": first["version"]})
        self.pages = ["home", "cases"]
        self.assertIsNone(self.ask().get_json()["findings"])
        self.pages = ["home"]
        self.assertEqual(self.ask().status_code, 403)
        self.assertEqual(server.app.test_client().get("/api/home/overview").status_code, 401)


if __name__ == "__main__":
    unittest.main()
