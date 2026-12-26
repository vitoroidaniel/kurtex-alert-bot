import json
import unittest
from datetime import date

from backend.ai.fleet_expenses import summarize
from backend.ai.unit_studio import build, months_back

TODAY = date(2026, 12, 26)


def case(cid, day, **more):
    return dict({"id": cid, "unit_number": "453", "vehicle_type": "truck", "status": "done", "opened_at": day + "T15:00:00+00:00",
                 "issue_text": "Nail in tire", "report_driver": "Vitalie", "agent_name": "Anton"}, **more)


CASES = [
    case("a", "2026-12-20", amount="550", shop_info="Love's 4471 - $550", workspace_attachments=[
        {"id": "p1", "category": "proof", "proof_type": "invoice", "name": "inv.pdf", "created_at": "2026-12-21"}, {"id": "f1", "name": "tire.jpg"}]),
    case("b", "2026-11-02", issue_text="Nail in tire.", expenses=[{"type": "Tires", "shop": "TA Joplin", "amount": "200"}, {"type": "Towing", "shop": "Big Tow", "amount": "100"}]),
    case("c", "2026-12-24", status="reported", issue_text="Truck losing power", report_driver="unknown", board_stage="dealer_shop"),
    case("d", "2026-10-01", unit_number="453 + R20", unit_equipment=json.dumps([["453", "truck"], ["R20", "reefer"]]), amount="900", shop_info="TK Omaha"),
    case("e", "2026-12-01", amount="9999", is_test=True),
    case("f", "2026-12-01", unit_number="4530", amount="70"),
]


def studio(**more):
    options = dict(local_date=lambda c: c["opened_at"][:10], today=TODAY, resolver=lambda c: ("Tires", "ai"),
                   person=lambda c: c.get("agent_name"), when=lambda v: v or "", media=lambda c: [])
    options.update(more)
    return build(CASES, "#453", "truck", **options)


class UnitStudio(unittest.TestCase):
    def test_counts_only_real_cases_of_this_unit(self):
        x = studio()
        self.assertEqual((x["total"], x["open"], x["done"]), (4, 1, 3))
        self.assertEqual([c["id"] for c in x["cases"]], ["c", "a", "b", "d"])
        self.assertEqual((x["first"], x["last"]), ("2026-10-01", "2026-12-24"))

    def test_money_is_the_same_as_in_fleet_expenses_and_shared_costs_stay_apart(self):
        money = studio()["money"]
        same = summarize([c for c in CASES if c["unit_number"] == "453"], lambda c: c["opened_at"][:10], "", "2026-12-31")
        self.assertEqual(money["total_cents"], same["total_cents"])
        self.assertEqual((money["total_cents"], money["priced"], money["no_invoice"]), (85000, 2, 1))
        self.assertEqual((money["shared_count"], money["shared_cents"]), (1, 90000))
        self.assertEqual([m["cents"] for m in money["months"]][-2:], [30000, 55000])

    def test_shops_repeats_drivers_and_partners(self):
        x = studio()
        self.assertEqual({s["name"]: s["cents"] for s in x["shops"]}, {"Love's 4471": 55000, "TA Joplin": 20000, "Big Tow": 10000, "TK Omaha": 0})
        self.assertEqual([(r["name"], r["count"]) for r in x["repeats"]], [("Nail in tire", 3)])
        self.assertEqual([d["name"] for d in x["drivers"]], ["Vitalie"])
        self.assertEqual([t["name"] for t in x["together"]], ["R20"])
        self.assertEqual([(i["id"], i["kind"], i["cents"]) for i in x["invoices"]], [("p1", "invoice", 55000)])
        self.assertEqual([f["name"] for f in x["files"]], ["tire.jpg"])

    def test_no_costs_without_the_permission(self):
        x = studio(money=False)
        self.assertIsNone(x["money"])
        self.assertNotIn("cents", json.dumps(x))

    def test_unknown_unit_is_empty(self):
        x = build(CASES, "999", "", local_date=lambda c: "2026-12-01", today=TODAY, resolver=lambda c: None, person=lambda c: "", when=str, media=lambda c: [])
        self.assertEqual((x["total"], x["cases"], x["money"]["total_cents"]), (0, [], 0))

    def test_twelve_months(self):
        self.assertEqual((months_back(TODAY)[0], months_back(TODAY)[-1], len(months_back(TODAY))), ("2026-01", "2026-12", 12))


if __name__ == "__main__":
    unittest.main()
