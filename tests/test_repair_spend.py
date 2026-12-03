import unittest
from datetime import date
from backend.core.repair_spend import amount_cents, build_repair_spend, period_bounds


class RepairSpendTests(unittest.TestCase):
    def test_amounts(self):
        self.assertEqual(amount_cents("$1,234.56"), 123456)
        self.assertEqual(amount_cents("0"), 0)
        self.assertEqual(amount_cents("USD 500"), 50000)
        for value in ("", None, "-50", "CAD 250", "$100 + $200", "2026-12-03", "quote $200", "500.999"):
            self.assertIsNone(amount_cents(value))

    def test_calendar(self):
        self.assertEqual(period_bounds("week", "2026-12-03"), (date(2026,11,30), date(2026,12,7)))
        self.assertEqual(period_bounds("month", "2026-12-03"), (date(2026,12,1), date(2027,1,1)))
        self.assertEqual(period_bounds("year", "2026-12-03"), (date(2026,1,1), date(2027,1,1)))
        with self.assertRaises(ValueError):
            period_bounds("invalid", "2026-12-03")

    def test_historical_and_active_costs(self):
        def row(id, **extra):
            return {"id": id, "status": "reported", "unit_number": "12", "issue_text": "Air leak",
                    "vehicle_type": "truck", "reported_at": "2026-12-01T06:00:00+00:00",
                    "shop_info": "Shop A", "report_driver": "Driver A", **extra}
        # Use dict updates to vary standard fields.
        rows = [row("1", amount="$1,200.50"), row("2", amount="500", closed_at="2026-12-02T00:00:00Z"),
                row("3", amount=""), row("4", amount="10000", is_test=True),
                row("5", amount="10000"), row("1", amount="$1,200.50")]
        rows[4]["reported_at"] = "2026-12-01T05:59:00Z"
        result = build_repair_spend(rows, *period_bounds("month", "2026-12-03"), "month")
        self.assertEqual(result["summary"]["total_cents"], 170050)
        self.assertEqual(result["summary"]["cases"], 3)
        self.assertEqual(result["summary"]["missing_amount"], 1)
        self.assertEqual(result["closed"]["total_cents"], 50000)
        self.assertEqual(result["rankings"]["drivers"]["by_cases"][0]["cases"], 3)
        self.assertEqual(result["trend"][0]["total_cents"], 170050)
        self.assertEqual(result["expensive"][0]["id"], "1")
        self.assertEqual(build_repair_spend(rows, *period_bounds("month", "2026-12-03"), "month", "reefer")["summary"]["cases"], 0)

    def test_previous_period_comparison(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        def row(id, day, amount):
            return {"id": id, "status": "reported", "unit_number": "12", "issue_text": "Air leak",
                    "vehicle_type": "truck", "reported_at": day + "T12:00:00Z", "amount": amount}
        rows = [row("a", "2026-12-02", "100"), row("b", "2026-11-02", "50"), row("c", "2026-11-10", "900"), row("b", "2026-11-02", "50")]
        with patch("backend.core.repair_spend.chicago_now", return_value=datetime(2026,12,3,12,tzinfo=timezone.utc)):
            result = build_repair_spend(rows, *period_bounds("month", "2026-12-03"), "month")
        self.assertEqual(result["summary"]["total_cents"], 10000)
        self.assertEqual(result["comparison"]["total_cents"], 5000)
        self.assertEqual(result["comparison"]["end"], "2026-11-03")

    def test_synthetic_cases_excluded_from_both_periods(self):
        def row(id, day, **extra):
            return {"id": id, "status": "reported", "unit_number": "12", "issue_text": "Air leak",
                    "vehicle_type": "truck", "reported_at": day + "T12:00:00Z", "amount": "100", **extra}
        rows = [row("real", "2026-12-02"), row("stg-capacity-v2-1", "2026-12-02"),
                row("stg-load-v1-1", "2026-11-02"), row("fixture", "2026-12-02", synthetic_dataset="staging-capacity-v2")]
        result = build_repair_spend(rows, *period_bounds("month", "2026-12-03"), "month")
        self.assertEqual(result["summary"]["total_cents"], 10000)
        self.assertEqual(result["comparison"]["total_cents"], 0)

    def test_simulation_dataset_is_separate(self):
        rows = [{"id": "stg-capacity-v2-1", "status": "reported", "unit_number": "CAP100", "issue_text": "Air leak", "vehicle_type": "truck", "reported_at": "2026-12-02T12:00:00Z", "amount": "250", "synthetic_dataset": "staging-capacity-v2"}, {"id": "real-1", "status": "reported", "unit_number": "42", "issue_text": "Air leak", "vehicle_type": "truck", "reported_at": "2026-12-02T12:00:00Z", "amount": "100"}]
        bounds = period_bounds("month", "2026-12-03")
        real = build_repair_spend(rows, *bounds, "month")
        simulated = build_repair_spend(rows, *bounds, "month", dataset="simulation")
        self.assertEqual(real["summary"]["total_cents"], 10000)
        self.assertEqual(real["excluded_simulated"], 1)
        self.assertEqual(simulated["summary"]["total_cents"], 25000)
        self.assertEqual(simulated["dataset"], "simulation")
