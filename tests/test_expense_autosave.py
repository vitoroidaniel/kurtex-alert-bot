import unittest
from backend.ai.fleet_expenses import normalize_expenses, expenses_total_str, expenses_shop_summary


class TestShopDrafts(unittest.TestCase):
    def test_type_only_survives_roundtrip_without_inventing_a_cost(self):
        row = dict(id="exp_1", type="Store", shop="", amount="", type_only=True)
        saved = normalize_expenses([row], strict=True, allowed_types=["Store"])
        self.assertEqual(saved, [row])
        self.assertEqual(normalize_expenses(saved), saved)
        self.assertEqual(expenses_total_str(saved), "")
        self.assertEqual(expenses_shop_summary(saved), "")

    def test_placeholder_and_unknown_type(self):
        self.assertEqual(normalize_expenses([{"type":"Shop repair"}], strict=True), [])
        with self.assertRaises(ValueError):
            normalize_expenses([{"type":"Unknown", "type_only":True}], strict=True, allowed_types=["Store"])

    def test_named_shop_and_existing_amount(self):
        rows = normalize_expenses([dict(type="Store", type_only=True, shop="Parts shop"),
                                   dict(type="Other", amount="120.55")], strict=True, allowed_types=["Store", "Other"])
        self.assertNotIn("type_only", rows[0])
        self.assertEqual(expenses_shop_summary(rows), "Parts shop")
        self.assertEqual(expenses_total_str(rows), "120.55")
