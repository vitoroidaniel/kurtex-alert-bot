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
