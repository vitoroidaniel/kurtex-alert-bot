import unittest
from backend.ai.parts.fleet_costs import matched_expense_lines

class FleetCostTests(unittest.TestCase):
    def test_only_matching_parts_expense_lines_not_case_totals(self):
        case={"id":"a","amount":"$999","expenses":[{"type":"Parts","shop":"PN TEST-123","amount":"125.50"},{"type":"Shop repair","shop":"TEST-123","amount":"200"},{"type":"Parts","shop":"TEST-1234","amount":"88"},{"type":"Parts","shop":"Different part","amount":"10"}]}
        rows=matched_expense_lines([case],"TEST-123")
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["amount_cents"],12550)
        self.assertEqual(rows[0]["price_scope"],"expense_line_total")

    def test_explicit_other_number_overrides_description(self):
        case={"id":"a","expenses":[{"type":"Parts","part_number":"OTHER-123","shop":"TEST-123","amount":"100"}]}
        self.assertEqual(matched_expense_lines([case],"TEST-123"),[])
