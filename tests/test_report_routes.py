"""Isolated report endpoint contracts; no production data or AI provider."""
from datetime import datetime, timezone
import unittest
from flask import Flask
from api.routes import reports, report_pdf
from backend.core.app_time import valid_date
from backend.core.case_presentation import case_local_date


class ReportRoutesTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.testing = True
        app.secret_key = "report-test-only"
        self.cases = [{"id":"qa","status":"done","opened_at":"2026-12-10",
                       "unit_number":"QA-1","agent_name":"QA","vehicle_type":"truck",
                       "group_name":"QA","issue_text":"Synthetic issue"}]
        now = lambda: datetime(2026,12,10,tzinfo=timezone.utc)
        def valid(value):
            try:
                datetime.strptime(value,"%Y-%m-%d")
                return True
            except ValueError:
                return False
        class Unavailable(RuntimeError):
            pass
        def top_units(*args):
            return []
        def no_ai(*args,**kwargs):
            raise AssertionError("Provider must not run when disabled")
        compute, _, _, _ = reports.register(
            app,app.logger,Unavailable,lambda:self.cases,valid,top_units,str,
            lambda:"2026-12-10",lambda:"2026-12-07",lambda:"2026-12-01",
            lambda c:c["opened_at"][:10],str,lambda c:c,now,lambda:False,no_ai)
        report_pdf.register(app,app.logger,Unavailable,compute,now)
        self.client=app.test_client()

    def test_permissions_and_reports(self):
        for url in ("/api/report","/api/report/pdf","/api/export"):
            self.assertEqual(self.client.get(url).status_code,401)
        self.assertEqual(self.client.post("/api/report/ai-draft",json={}).status_code,401)
        with self.client.session_transaction() as session:
            session["user"]={"id":1}
        res=self.client.get("/api/report")
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.json["total"],1)
        self.assertEqual(res.json["done"],1)
        self.assertEqual(self.client.get("/api/report?period=custom&from=bad").status_code,400)
        draft=self.client.post("/api/report/ai-draft",json={})
        self.assertEqual(draft.status_code,200)
        self.assertEqual(draft.json["data"]["total"],1)
        self.assertTrue(draft.json["narrative"]["headline"])
        export=self.client.get("/api/export")
        self.assertEqual(export.status_code,200)
        self.assertIn(b"QA-1",export.data)
        pdf=self.client.get("/api/report/pdf")
        self.assertEqual(pdf.status_code,200)
        self.assertTrue(pdf.data.startswith(b"%PDF-"))


    def test_report_provider_keeps_exact_chicago_dates_and_validates_before_loading(self):
        app = Flask(__name__)
        app.testing = True
        windows = []
        now = lambda: datetime(2026, 12, 10, 17, tzinfo=timezone.utc)

        def candidates(lower, upper):
            windows.append((lower, upper))
            return [
                {**self.cases[0], "opened_at": "2026-12-10T05:59:59+00:00"},
                {**self.cases[0], "opened_at": "2026-12-11T05:59:59+00:00"},
                {**self.cases[0], "opened_at": "2026-12-11T06:00:00+00:00"},
            ]

        reports.register_report(
            app, app.logger, RuntimeError, candidates, valid_date, reports.top_units_for,
            lambda: "2026-12-10", lambda: "2026-12-07", lambda: "2026-12-01",
            case_local_date, str, lambda case: case, now, viewer=lambda: {"id": 1},
        )
        client = app.test_client()
        invalid = client.get("/api/report?period=custom&from=2026-12-11&to=2026-12-10")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(windows, [])
        report = client.get("/api/report?period=custom&from=2026-12-10&to=2026-12-10")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json["total"], 1)
        self.assertEqual(windows, [("2026-12-10", "2026-12-10")])


if __name__=="__main__":
    unittest.main()
