"""Cards under AI answers: every figure comes from the same report as Fleet Expenses."""
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
import api.server as server
from backend.ai import report_cards


def case(n, days, amount="", unit="205", kind="Truck", issue="Air line leaking", **more):
    opened = server.chicago_now() - timedelta(days=days)
    return dict(id=f"c{n}", unit_number=unit, vehicle_type=kind, issue_text=issue, description=issue, status="done" if amount else "assigned", opened_at=opened.isoformat(),
                amount=amount, shop_info="TA Wells" if amount else "", agent_name="Alex", group_name="GR Caple", report_driver="Sergei", **more)


class ReportCards(unittest.TestCase):
    def ask(self, question, cases, history=(), lang="en"):
        with patch.object(server, "load_cases", return_value=cases):
            return server._try_fast_case_query_answer(question, list(history), lang, {})

    def test_change_needs_two_recorded_periods(self):
        now = [case(n, 1, "200.00") for n in range(4)]
        before = [case(10 + n, 9, "100.00") for n in range(4)]
        first = [case(99, 20, "1.00")]
        _, card = self.ask("expenses last week", now + before + first)
        self.assertEqual((card["stats"][0]["value"], card["stats"][0]["change"], card["stats"][0]["note"]), ("$800.00", 100, "$400.00"))
        _, card = self.ask("expenses last week", now + before[:1])
        self.assertIsNone(card["stats"][0]["change"])
        self.assertIn("No comparison", card["notes"][0])

    def test_question_on_the_live_board_gets_the_same_card(self):
        cases = [case(n, 0, "250.00") for n in range(3)] + [case(9, 0, "600.00", unit="308", kind="Trailer")]
        for text in ("how much did we spend today?", "how much did we spend today?\n\n[Live Board Summary]\nUnit 1 open"):
            answer, card = self.ask(text, cases)
            self.assertIn("$1,350.00", answer)
            self.assertEqual(card["stats"][0]["value"], "$1,350.00")
        _, card = self.ask("how much did unit 308 cost today?", cases)
        self.assertEqual(card["stats"][0]["value"], "$600.00")
        _, card = self.ask("and for trailers?", cases, [{"role": "user", "content": "how much did we spend today?"}])
        self.assertEqual(card["stats"][0]["value"], "$600.00")

    def test_price_of_a_part_and_advice_go_to_the_model(self):
        self.assertFalse(report_cards.about_money("how much does a brake chamber cost?"))
        self.assertEqual(self.ask("how can we reduce repair costs?", [case(1, 0, "10")]), (None, None))

    def test_case_list_and_board_summary_have_rows(self):
        cases = [case(n, 0) for n in range(7)]
        answer, card = self.ask("5 recent air leak cases", cases)
        self.assertEqual(len(card["lists"][0]["items"]), 5)
        self.assertNotIn("1.", card["lead"])
        _, card = self.ask("Board summary for today", cases)
        self.assertEqual([s["value"] for s in card["stats"]], ["7", "0", "7", "0"])
        self.assertEqual(sum(l["total"] for l in card["lists"]), 7)

    def test_fleet_expenses_button_keeps_its_period(self):
        today = server.chicago_now().date().isoformat()
        context = json.dumps({"kind": "fleet_expense_analysis", "period": {"start": today, "end": today}, "filters": {"type": "Trailer"}}, separators=(",", ":"))
        with patch.object(server, "load_cases", return_value=[case(1, 0, "50.00"), case(2, 0, "70.00", kind="Trailer"), case(3, 3, "900.00", kind="Trailer")]):
            _, card = server._ai_expense_action("Summarize fleet repair expenses", context, "en")
        self.assertEqual(card["stats"][0]["value"], "$70.00")


if __name__ == "__main__":
    unittest.main()
