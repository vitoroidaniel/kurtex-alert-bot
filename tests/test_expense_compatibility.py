import unittest
from backend.ai.fleet_expenses import amount_cents, resolve_case_expense, case_expense_items

class ExpenseCompatibilityTests(unittest.TestCase):
    def test_trailing_dollar(self):
        for raw in ("450$", "$450 USD", "USD 450", "450 $"):
            self.assertEqual(amount_cents(raw), 45000)
        for raw in ("~450", "450-500", "450 EUR", "12,34", "$450$"):
            self.assertIsNone(amount_cents(raw))

    def test_legacy_alias(self):
        r = resolve_case_expense({"amount": "", "repair_amount": "450$", "expenses": [{"shop":"Shop"}]})
        self.assertEqual((r["source"], r["total_cents"]), ("repair_amount", 45000))

    def test_no_double_counting(self):
        case = {"amount": "450", "expenses": [{"amount":"250"}, {"amount":"200"}]}
        self.assertEqual(case_expense_items(case)[0], 45000)
        self.assertEqual(resolve_case_expense(case)["status"], "priced")

    def test_conflict(self):
        r = resolve_case_expense({"amount": "450", "expenses": [{"amount":"200"}]})
        self.assertEqual(r["status"], "conflict")
        self.assertEqual(r["total_cents"], 20000)

    def test_ambiguous_raw_is_preserved(self):
        r = resolve_case_expense({"amount": "~450"})
        self.assertEqual((r["status"], r["legacy_raw"], r["total_cents"]), ("unverified", "~450", None))

    def test_historical_data_is_not_live(self):
        r = resolve_case_expense({"amount": "", "shop_info":"Shop", "report_data":{"amount":"450"}})
        self.assertEqual((r["status"], r["total_cents"]), ("missing", None))

    def test_explicit_zero(self):
        self.assertEqual(resolve_case_expense({"amount": "0"})["status"], "zero")
