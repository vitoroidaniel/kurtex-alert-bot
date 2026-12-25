"""One person has one name in the counts, whatever Telegram name a case was saved with."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
import api.server as server

USERS = [{"id": 11, "name": "Victor", "username": "vmitrea", "role": "super_admin"}, {"id": 12, "name": "Daniel", "username": "storm", "role": "agent"},
         {"id": 13, "name": "Daniel", "username": "dev", "role": "developer"}, {"id": 14, "name": "Petru", "username": "", "role": "agent"}]


class AgentNames(unittest.TestCase):
    def person(self, **case):
        with patch("backend.storage.user_store.get_all_user_dicts", return_value=USERS):
            return server.agent_person(case)

    def test_the_account_decides(self):
        self.assertEqual(self.person(agent_id=11, agent_name="Mitrea Victor")[2], "Victor")
        self.assertEqual(self.person(agent_name="Mitrea Victor", agent_username="@VMitrea")[:2], ("11", "11"))
        self.assertEqual(self.person(agent_name="petru")[0], "14")

    def test_nobody_is_guessed(self):
        self.assertEqual(self.person(agent_name="Daniel"), ("daniel", "", "Daniel"))
        self.assertNotEqual(self.person(agent_id=99, agent_name="Victor")[0], "11")
        self.assertEqual(self.person(agent_id=99, agent_name="Tom")[2], "Tom")

    def test_stats_count_a_person_once(self):
        today = server.chicago_now().isoformat()
        cases = [dict(id=str(i), agent_id=11, agent_name=n, status=s, opened_at=today, unit_number="", vehicle_type="", description="")
                 for i, (n, s) in enumerate([("Mitrea Victor", "done"), ("Victor", "assigned"), ("Victor", "done")])]
        client = server.app.test_client()
        with client.session_transaction() as session:
            session["user"] = {"id": 11, "role": "developer", "name": "Victor"}
        with patch("backend.storage.user_store.get_all_user_dicts", return_value=USERS), patch.object(server, "load_cases", return_value=cases):
            stats = client.get("/api/stats").get_json()
        agents = stats["performance_day"]["agents"]
        self.assertEqual([(a["id"], a["name"], a["handled"], a["resolved"]) for a in agents], [("11", "Victor", 3, 2)])
        self.assertEqual(stats["leaderboard_day"], [{"name": "Victor", "count": 3}])


if __name__ == "__main__":
    unittest.main()
