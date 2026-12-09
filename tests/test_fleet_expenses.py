import unittest
from backend.ai.fleet_expenses import amount_cents,summarize,report
class ExpenseTests(unittest.TestCase):
    def test_amount(self):
        self.assertEqual(amount_cents("$1,234.50"),123450)
        self.assertEqual(amount_cents("0"),0)
        self.assertIsNone(amount_cents("2026-12-04"))
        self.assertIsNone(amount_cents("EUR 50"))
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
        for key in ("types","categories","shops","units","trend"):
            self.assertEqual(sum(v["cents"] for v in x[key]),42550)
        self.assertEqual(x["signals"]["highest_repair"]["cents"],25050)
        self.assertNotIn("test", x["filter_options"]["shop"])
