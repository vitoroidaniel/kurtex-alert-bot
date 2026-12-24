import unittest
from backend.ai.fleet_expenses import (
    amount_cents,
    expenses_shop_summary,
    expenses_total_str,
    format_expenses_summary,
    normalize_expenses,
    report,
    summarize,
    highlight_facts,
    checked_highlight,
)
class ExpenseTests(unittest.TestCase):
    def test_amount(self):
        self.assertEqual(amount_cents("$1,234.50"),123450)
        self.assertEqual(amount_cents("0"),0)
        self.assertIsNone(amount_cents("2026-12-04"))
        self.assertIsNone(amount_cents("EUR 50"))
    def test_legacy_trailing_dollar_amounts(self):
        for raw, expected in (("450$", 45000), ("1,200.50 $", 120050), ("450$ USD", 45000)):
            with self.subTest(raw=raw):
                self.assertEqual(amount_cents(raw), expected)
                case = {"id": "legacy", "amount": raw, "shop_info": "Repair shop"}
                result = summarize([case], lambda c: "2026-12-01", "", "2026-12-31")
                self.assertEqual(result["total_cents"], expected)
        for raw in ("~500", "450-500", "12,34", "450 EUR", "$450$"):
            self.assertIsNone(amount_cents(raw))

    def test_dedup(self):
        c={"id":"1","amount":"10","issue_text":"tire","workspace_attachments":[{"id":"a","category":"proof","proof_type":"invoice"}]}
        x=summarize([c,c,{"id":"2","amount":""}],lambda c:"2026-12-01","","2026-12-31")
        self.assertEqual(x["total_cents"],1000)
        self.assertEqual(x["missing_amount"],0)
        self.assertEqual(len(x["rows"]),1)
        self.assertEqual(x["missing_invoice"],0)

    def test_comparison(self):
        cases=[{"id":"a","amount":"100","date":"2026-12-02"},{"id":"b","amount":"50","date":"2026-11-30"},{"id":"c","amount":"0","date":"2026-12-02"},{"id":"d","date":"2026-12-02"}]
        x=report(cases,lambda c:c["date"],"2026-12-01","2026-12-02")
        self.assertEqual(x["total_cents"],10000)
        self.assertEqual(x["previous"]["total_cents"],5000)
        self.assertEqual(x["priced"],1)
        self.assertEqual(x["trend"][0]["cents"],0)

    def test_explicit_test_flags_and_dummy_shops_exclude_expenses(self):
        cases=[
            {"id":"group","amount":"100.25","group_name":"Testing","vehicle_type":"truck","unit_number":"T1","date":"2026-12-01"},
            {"id":"suspect","amount":"200.75","vehicle_type":"truck","unit_number":"t1","date":"2026-12-01","workspace_notes":[{"system":True,"kind":"test_suspect","pinned":True}]},
            {"id":"reefer","amount":"250","vehicle_type":"reefer","unit_number":"R1","date":"2026-12-02"},
            {"id":"lane","amount":"300","board_stage":"Test","date":"2026-12-02"},
            {"id":"shop","amount":"25","shop_info":"test","date":"2026-12-02"},
            {"id":"dummy","amount":"10","unit_number":"1","report_driver":"1","issue_text":"1","date":"2026-12-02"},
            {"id":"marked","amount":"999","is_test":True,"test_marked_by_id":"dev","date":"2026-12-02"},
            {"id":"legacy-marked","amount":"999","is_testing":True,"date":"2026-12-02"},
            {"id":"unmarked","amount":"50","is_test":False,"group_name":"Test","date":"2026-12-02"},
            {"id":"previous","repair_amount":"$40.50","group_name":"Testing","date":"2026-11-30"},
            {"id":"previous-marked","amount":"999","is_test":True,"date":"2026-11-30"},
            {"id":"zero","amount":"0","date":"2026-12-02"},
            {"id":"missing","amount":"","date":"2026-12-02"}]
        result=report(cases,lambda c:c["date"],"2026-12-01","2026-12-02")
        self.assertEqual(result["total_cents"],91100)
        self.assertEqual(result["previous"]["total_cents"],4050)
        self.assertEqual(result["priced"],6)
        self.assertEqual({r["id"] for r in result["rows"]},{"group","suspect","reefer","lane","dummy","unmarked"})
        self.assertEqual(result["signals"]["peak_day"]["date"],"2026-12-02")
        self.assertEqual(result["signals"]["peak_day"]["cents"],61000)
        self.assertEqual(result["signals"]["equipment"]["Truck"]["count"],2)
        self.assertEqual(result["signals"]["equipment"]["Reefer"]["unit"],"R1")
        self.assertIsNone(result["signals"]["equipment"]["Trailer"])
        for key in ("types","categories","shops","units","trend"):
            self.assertEqual(sum(v["cents"] for v in result[key]),result["total_cents"])

    def test_live_board_category_authority(self):
        cases=[
            {"id":"a","amount":"100","issue_text":"tire","issue_category":"Custom brake service","issue_category_source":"manual"},
            {"id":"b","amount":"50","issue_text":"unknown"},
            {"id":"c","amount":"25","issue_text":"tire"},
        ]
        result=report(cases,lambda c:"2026-12-01","2026-12-01","2026-12-01",lambda c:("Electrical","ai") if c["id"]=="b" else ("",""))
        self.assertEqual({r["id"]:r["category"] for r in result["rows"]},{"a":"Custom brake service","b":"Electrical","c":"No issue category"})
        self.assertEqual(result["category_coverage"],{"categorized":2,"missing":1})
        self.assertEqual(sum(v["cents"] for v in result["categories"]),result["total_cents"])

    def test_filters_preserve_comparable_periods_and_breakdowns(self):
        cases=[
            {"id":"current-truck","amount":"112","date":"2026-12-02","vehicle_type":"truck","unit_number":"T1","issue_category":"Brakes","shop_info":"Shop A","workspace_attachments":[{"id":"i","category":"proof","proof_type":"invoice"}]},
            {"id":"prior-truck","amount":"100","date":"2026-11-30","vehicle_type":"truck","unit_number":"T1","issue_category":"Brakes","shop_info":"Shop A","workspace_attachments":[{"id":"j","category":"proof","proof_type":"invoice"}]},
            {"id":"current-reefer","amount":"900","date":"2026-12-02","vehicle_type":"reefer","unit_number":"R1","issue_category":"Cooling","shop_info":"Shop B"},
            {"id":"current-no-invoice","amount":"300","date":"2026-12-01","vehicle_type":"truck","unit_number":"T2","issue_category":"Brakes","shop_info":"Shop A"},
        ]
        filters={"type":"Truck","category":"Brakes","shop":"Shop A","search":"T1","invoice":"with","min_cents":10000,"max_cents":20000}
        result=report(cases,lambda c:c["date"],"2026-12-01","2026-12-02",filters=filters)
        self.assertEqual(result["total_cents"],11200)
        self.assertEqual(result["previous"]["total_cents"],10000)
        self.assertEqual(result["priced"],1)
        self.assertEqual(result["filters"],filters)
        self.assertEqual(result["filter_options"]["type"],["Reefer","Truck"])
        self.assertEqual(sum(v["cents"] for v in result["types"]),11200)
        self.assertEqual(sum(v["cents"] for v in result["categories"]),11200)
        self.assertEqual(sum(v["cents"] for v in result["trend"]),11200)
        self.assertEqual(result["signals"]["peak_day"]["cents"],11200)

    def test_coverage_review_list_and_comparable_period(self):
        def proof(name):return [{"id":"i","category":"proof","proof_type":"invoice","name":name}]
        cases=[
            {"id":"first","amount":"10","status":"done","shop_info":"A","date":"2026-11-23","workspace_attachments":proof("Invoice.pdf")},
            {"id":"ok","amount":"100","status":"done","shop_info":"A","date":"2026-12-02","workspace_attachments":proof("Invoice.pdf")},
            {"id":"est","amount":"300","status":"done","shop_info":"A","date":"2026-12-02","workspace_attachments":proof("Estimate_44.pdf")},
            {"id":"bare","amount":"200","status":"done","date":"2026-12-02"},
            {"id":"shop-only","status":"done","shop_info":"B","date":"2026-12-02"},
            {"id":"open-shop","status":"assigned","shop_info":"B","date":"2026-12-02"},
            {"id":"free","amount":"0","status":"done","shop_info":"B","date":"2026-12-02"},
            {"id":"plain","status":"done","date":"2026-12-02"},
            {"id":"lost","status":"missed","date":"2026-12-02"},
        ]
        x=report(cases,lambda c:c["date"],"2026-12-01","2026-12-24")
        self.assertEqual((x["cases_total"],x["priced"],x["recording_since"]),(7,3,"2026-11-23"))
        self.assertEqual([(r["id"],r["reasons"]) for r in x["review"]],[("est",["estimate"]),("bare",["no_receipt","no_shop"]),("shop-only",["no_amount"])])
        self.assertFalse(x["previous"]["comparable"])
        self.assertTrue(report(cases,lambda c:c["date"],"2026-12-02","2026-12-08")["previous"]["comparable"])

    def test_equipment_filter_keeps_other_types_and_counts_its_own_cases(self):
        cases=[{"id":"a","amount":"10","vehicle_type":"truck"},{"id":"b","amount":"20","vehicle_type":"reefer"},{"id":"c","vehicle_type":"truck"},{"id":"d","vehicle_type":"reefer"},{"id":"e","vehicle_type":"reefer"}]
        x=report(cases,lambda c:"2026-12-01","2026-12-01","2026-12-01",filters={"type":"Truck"})
        self.assertEqual((x["total_cents"],x["priced"],x["cases_total"]),(1000,1,2))
        self.assertEqual({v["label"]:v["cents"] for v in x["types_all"]},{"Truck":1000,"Reefer":2000})

    def test_ai_highlight_may_not_invent_numbers(self):
        cases=[{"id":str(i),"amount":"100","date":"2026-12-02","vehicle_type":"truck","unit_number":"T1","issue_category":"Tires"} for i in range(3)]
        facts=highlight_facts(report(cases,lambda c:c["date"],"2026-12-01","2026-12-02"))
        self.assertIn("3 repairs with a recorded cost, $300.00 in total, $100.00 on average.",facts)
        self.assertNotIn("period before"," ".join(facts))
        good="Tires took 100% of the money: $300.00 over 3 repairs."
        self.assertEqual(checked_highlight(good,facts),good)
        self.assertEqual(checked_highlight("Spending rose 45% to $300.00 this month.",facts),"")
        self.assertEqual(checked_highlight("**Tires** took 100% of the money.",facts),"")
        self.assertEqual(highlight_facts(report([],lambda c:"","2026-12-01","2026-12-02")),[])

    def test_tows_have_their_own_category(self):
        def case(i,issue,**k):return dict({"id":i,"amount":"100","issue_text":issue,"issue_category":"Tires","issue_category_source":"ai"},**k)
        cases=[case("a","Stucked"),case("b","Truck is stuck in the mud"),case("c","Slipped off the road"),case("d","Blocked in the snow"),
               case("e","No power",expenses=[{"type":"Towing","amount":"80"},{"type":"Parts","amount":"20"}]),
               case("f","Brakes stuck"),case("g","Blown tire on the road"),case("h","Stuck",issue_category_source="manual"),case("i","Rust stuck on lug nut")]
        x=report(cases,lambda c:"2026-12-01","2026-12-01","2026-12-01")
        self.assertEqual({r["id"] for r in x["rows"] if r["category"]=="Towing"},set("abcde"))
        self.assertEqual(cases[0]["issue_category"],"Tires")

    def test_filter_no_invoice_and_empty_result(self):
        cases=[{"id":"a","amount":"100","date":"2026-12-01","vehicle_type":"truck","unit_number":"T1"}]
        result=report(cases,lambda c:c["date"],"2026-12-01","2026-12-01",filters={"invoice":"without"})
        self.assertEqual(result["priced"],1)
        empty=report(cases,lambda c:c["date"],"2026-12-01","2026-12-01",filters={"invoice":"with"})
        self.assertEqual(empty["total_cents"],0)
        self.assertEqual(empty["priced"],0)
        self.assertEqual(empty["rows"],[])
        self.assertEqual(empty["previous"]["total_cents"],0)
        self.assertEqual(empty["filter_options"]["type"],["Truck"])

    def test_dummy_shop_costs_do_not_contaminate_any_breakdown(self):
        cases = [
            {"id":"dummy1","amount":"1234567.00","shop_info":"test","unit_number":"125","issue_category":"Other / General"},
            {"id":"dummy2","amount":"12345.00","shop_info":"  TEST  ","unit_number":"125","issue_category":"Other / General"},
            {"id":"legacy-shop","amount":"100000","shop_name":"Dummy Shop"},
            {"id":"real","amount":"250.50","group_name":"Testing","shop_info":"Testing and Diagnostics Center","unit_number":"125","issue_category":"Tires"},
            {"id":"real2","amount":"125","group_name":"Test","shop_info":"Test & Repair LLC","issue_text":"pressure test"},
            {"id":"no-shop","amount":"50","group_name":"Testing"},
            {"id":"marked","amount":"999","is_test":True,"shop_info":"Real Shop"},
        ]
        x=report(cases,lambda c:"2026-12-01","2026-12-01","2026-12-01")
        self.assertEqual(x["total_cents"],42550)
        self.assertEqual(x["priced"],3)
        self.assertEqual({row["id"] for row in x["rows"]},{"real","real2","no-shop"})
        for key in ("types","categories","shops","units","trend","expense_types"):
            self.assertEqual(sum(v["cents"] for v in x[key]),42550)
        self.assertEqual(x["signals"]["highest_repair"]["cents"],25050)
        self.assertNotIn("test", x["filter_options"]["shop"])

    def test_itemized_expenses_no_double_counting_and_type_breakdown(self):
        cases=[
            {
                "id":"multi-1",
                "amount":"1480.00",
                "shop_info":"ABC Towing · Midwest Diesel",
                "expenses":[
                    {"id":"e1","type":"Towing","shop":"ABC Towing","amount":"480.00"},
                    {"id":"e2","type":"Shop repair","shop":"Midwest Diesel","amount":"1000.00"},
                ],
                "date":"2026-12-02",
                "vehicle_type":"truck",
                "unit_number":"T101",
                "issue_category":"Engine",
            },
            {
                "id":"multi-2",
                "amount":"650.00",
                "expenses":[
                    {"id":"e3","type":"Road service","amount":"350.00"},
                    {"id":"e4","type":"Parts","amount":"120.00"},
                    {"id":"e5","type":"Parts","amount":"180.00"},
                ],
                "date":"2026-12-02",
                "vehicle_type":"trailer",
                "unit_number":"TR22",
                "issue_category":"Tires",
                "shop_info":"Love's Roadside",
            },
            {
                "id":"legacy-1",
                "amount":"250.00",
                "date":"2026-12-01",
                "vehicle_type":"truck",
                "unit_number":"T102",
                "issue_category":"Brakes",
                "shop_info":"TA Truck Service",
            },
        ]
        result=report(cases,lambda c:c["date"],"2026-12-01","2026-12-02")
        # Combined total = 1480 + 650 + 250 = 2380.00 — never double counted
        self.assertEqual(result["total_cents"],238000)
        self.assertEqual(result["priced"],3)
        self.assertEqual(result["highest_cents"],148000)
        # Sum of expense_types must equal total_cents exactly
        self.assertEqual(sum(x["cents"] for x in result["expense_types"]),result["total_cents"])
        by_type={x["label"]:x for x in result["expense_types"]}
        self.assertEqual(by_type["Shop repair"]["cents"],100000)
        self.assertEqual(by_type["Shop repair"]["cases"],1)
        self.assertEqual(by_type["Towing"]["cents"],48000)
        self.assertEqual(by_type["Road service"]["cents"],35000)
        self.assertEqual(by_type["Parts"]["cents"],30000)
        self.assertEqual(by_type["Parts"]["count"],2)
        self.assertEqual(by_type["Parts"]["cases"],1)
        self.assertEqual(by_type["Unitemized"]["cents"],25000)
        self.assertTrue(by_type["Unitemized"]["unitemized"])
        # Unitemized stays sorted after named expense types
        self.assertEqual(result["expense_types"][-1]["label"],"Unitemized")
        self.assertEqual(result["expense_type_coverage"],{
            "itemized_cases":2,
            "unitemized_cases":1,
            "itemized_cents":213000,
            "unitemized_cents":25000,
        })
        # Filter by expense_type matches only towing case
        towing_only=report(cases,lambda c:c["date"],"2026-12-01","2026-12-02",filters={"expense_type":"Towing"})
        self.assertEqual(towing_only["priced"],1)
        self.assertEqual(towing_only["total_cents"],148000)
        # Shop breakdown splits spend cleanly across per-item shops with zero double-counting
        self.assertEqual(sum(x["cents"] for x in result["shops"]),result["total_cents"])
        by_shop={x["label"]:x for x in result["shops"]}
        self.assertEqual(by_shop["ABC Towing"]["cents"],48000)
        self.assertEqual(by_shop["Midwest Diesel"]["cents"],100000)
        self.assertEqual(by_shop["Love's Roadside"]["cents"],65000)
        self.assertEqual(by_shop["TA Truck Service"]["cents"],25000)

    def test_normalize_expenses_validation(self):
        items=normalize_expenses([
            {"type":"roadside","shop":"Road Ranger #12","amount":"$220.5"},
            {"type":"Towing","shop":"","amount":""},
            {"type":"Shop repair","shop":"TA Petro Joplin","amount":"1,259.50"},
            {"type":"Parts","shop":"Kenworth Parts Desk","amount":""},
        ],strict=True)
        self.assertEqual(len(items),3)
        self.assertEqual(items[0]["type"],"Road service")
        self.assertEqual(items[0]["shop"],"Road Ranger #12")
        self.assertEqual(items[0]["amount"],"220.50")
        self.assertEqual(items[1]["type"],"Shop repair")
        self.assertEqual(items[1]["shop"],"TA Petro Joplin")
        self.assertEqual(items[1]["amount"],"1259.50")
        self.assertEqual(items[2]["type"],"Parts")
        self.assertEqual(items[2]["shop"],"Kenworth Parts Desk")
        self.assertEqual(items[2]["amount"],"")
        self.assertEqual(expenses_total_str(items),"1480.00")
        self.assertEqual(expenses_shop_summary(items),"Road Ranger #12 · TA Petro Joplin · Kenworth Parts Desk")
        self.assertEqual(
            format_expenses_summary(items),
            "Road service (Road Ranger #12) $220.50 + Shop repair (TA Petro Joplin) $1,259.50 + Parts (Kenworth Parts Desk)",
        )
        with self.assertRaises(ValueError):
            normalize_expenses([{"type":"UnknownType","amount":"10"}],strict=True)
        with self.assertRaises(ValueError):
            normalize_expenses([{"type":"Towing","amount":"-5"}],strict=True)
        with self.assertRaises(ValueError):
            normalize_expenses([{"type":"Towing","amount":"12.345"}],strict=True)

    def test_workspace_case_expenses_storage_history_and_merge(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from backend.storage import case_store, db

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.object(case_store, "_storage_dir", return_value=data_dir):
                actor = {"id": 201, "name": "Alex M.", "role": "agent", "username": "alexm"}
                with db.write_tx(data_dir) as conn:
                    conn.execute(
                        "INSERT INTO users(id,name,username,role) VALUES (?,?,?,?)",
                        (actor["id"], actor["name"], actor["username"], actor["role"]),
                    )
                created = case_store.workspace_write(
                    actor,
                    {
                        "id": "CASE-EXP-1",
                        "request_id": "req-exp-1",
                        "driver": "Sam D.",
                        "unit_number": "T900",
                        "issue": "Blown turbo hose",
                        "vehicle_type": "truck",
                        "priority": "high",
                        "target_agent": {"id": 201, "name": "Alex M.", "username": "alexm"},
                    },
                )
                rev0 = case_store.workspace_revision(created)
                exp_list = normalize_expenses([
                    {"type": "Towing", "amount": "480.00"},
                    {"type": "Shop repair", "amount": "1000.00"},
                ], strict=True)
                saved = case_store.workspace_write(
                    actor,
                    {
                        "action": "edit",
                        "revision": rev0,
                        "fields": {"expenses": exp_list, "amount": expenses_total_str(exp_list)},
                        "base_fields": {"expenses": [], "amount": ""},
                    },
                    "CASE-EXP-1",
                )
                self.assertEqual(saved["amount"], "1480.00")
                self.assertEqual(len(saved["expenses"]), 2)
                last_hist = saved["workspace_history"][-1]
                self.assertTrue(any(ch["field"] == "expenses" and "Towing $480.00" in ch["to"] for ch in last_hist["changes"]))

                # Concurrent non-overlapping shop_info edit with stale revision still merges cleanly
                rev1 = case_store.workspace_revision(saved)
                case_store.workspace_write(
                    actor,
                    {"action": "edit", "revision": rev1, "fields": {"shop_info": "Freightliner East"}, "base_fields": {"shop_info": ""}},
                    "CASE-EXP-1",
                )
                exp_list_2 = normalize_expenses([
                    {"type": "Towing", "amount": "480.00"},
                    {"type": "Shop repair", "amount": "1000.00"},
                    {"type": "Parts", "amount": "220.00"},
                ], strict=True)
                merged = case_store.workspace_write(
                    actor,
                    {
                        "action": "edit",
                        "revision": rev1,
                        "fields": {"expenses": exp_list_2, "amount": expenses_total_str(exp_list_2)},
                        "base_fields": {"expenses": exp_list, "amount": "1480.00"},
                    },
                    "CASE-EXP-1",
                )
                self.assertEqual(merged["amount"], "1700.00")
                self.assertEqual(merged["shop_info"], "Freightliner East")
                self.assertEqual(len(merged["expenses"]), 3)

                # Direct amount overwrite without expenses clears stale breakdown so totals never diverge
                rev2 = case_store.workspace_revision(merged)
                overwritten = case_store.workspace_write(
                    actor,
                    {"action": "edit", "revision": rev2, "fields": {"amount": "900.00"}},
                    "CASE-EXP-1",
                )
                self.assertEqual(overwritten["amount"], "900.00")
                self.assertEqual(overwritten["expenses"], [])
