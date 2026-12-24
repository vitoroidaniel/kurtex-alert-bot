import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from api import server


def case(i, text, **k):
    at = datetime.now(timezone.utc) - timedelta(days=i % 5)
    return dict({"id": str(i), "unit_number": "R1", "vehicle_type": "trailer", "status": "done", "issue_text": text, "opened_at": at.isoformat()}, **k)


class FleetStatusNumbers(unittest.TestCase):
    def get(self, url, cases):
        with patch.object(server, "load_cases", lambda *a, **k: cases), patch.object(server.kurtex_db, "get_version", lambda *a, **k: id(cases)):
            client = server.app.test_client()
            with client.session_transaction() as s:
                s["user"] = {"id": 1, "role": "developer"}
            return client.get(url).get_json()

    def test_test_cases_are_not_fleet_spend(self):
        x = self.get("/api/fleet", [case(1, "Flat tire", amount="100"), case(2, "x", amount="1234567", shop_info="test"), case(3, "y", amount="12345", is_test=True)])
        self.assertEqual((x["total_reports"], x["insights_summary"]["total_cost_cents"]), (1, 10000))

    def test_case_with_two_problems_counts_once_per_unit(self):
        x = self.get("/api/recurring_problems", [case(i, "reefer cooling fault", amount="50", status="open" if i == 1 else "done") for i in range(5)] + [case(9, "reefer cooling", is_test=True)])
        self.assertEqual({r["count"] for r in x["items"]}, {5})
        self.assertGreater(len(x["items"]), 1)
        self.assertEqual({(r["unit_count"], r["unit_open"], r["unit_cost_cents"]) for r in x["items"]}, {(5, 1, 25000)})
        self.assertEqual((x["total_units"], x["many_units"]), (1, 1))

    def test_trend_line_adds_up_to_the_total(self):
        cases = [case(i, "Flat tire") for i in range(10)]
        for days in (7, 30, 90):
            x = self.get(f"/api/trends?period={days}", cases)
            self.assertEqual(sum(x["daily"]["cases"]), x["metrics"]["total"])
            self.assertEqual(sum(x["daily"]["resolved"]), x["metrics"]["resolved"])


if __name__ == "__main__":
    unittest.main()
