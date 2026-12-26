"""Test extracted Home endpoints and repeat-repair detection with synthetic cases."""
from datetime import datetime, timezone
import unittest
from flask import Flask
from api.routes import home


class HomeRoutesTests(unittest.TestCase):
    def test_followup_and_permissions(self):
        app = Flask(__name__)
        app.secret_key = "home-test"
        app.testing = True
        now = lambda: datetime(2026,12,10,tzinfo=timezone.utc)
        cases = [
            {"id":"prior","status":"closed","opened_at":"2026-11-20","unit_number":"QA-1","issue_text":"brake leak"},
            {"id":"current","status":"reported","opened_at":"2026-12-01","unit_number":"QA-1","issue_text":"brake chamber"},
            {"id":"unrelated","status":"reported","opened_at":"2026-12-02","unit_number":"QA-1","issue_text":"tire repair"},
        ]
        def no_ai(*args,**kwargs):
            raise RuntimeError("Synthetic offline")
        allowed=["cases"]
        home.register(app,app.logger,lambda:cases,lambda c:c["opened_at"],lambda c:False,
                      lambda c:c,no_ai,lambda:allowed,lambda v:datetime.fromisoformat(v).replace(tzinfo=timezone.utc),now)
        client=app.test_client()
        self.assertEqual(client.get("/api/home/ai-summary").status_code,401)
        with client.session_transaction() as session:
            session["user"]={"id":1,"role":"agent"}
        response=client.get("/api/home/ai-summary")
        self.assertEqual(response.status_code,200)
        result=[x for x in response.json["insights"] if x["type"]=="repair_followup"]
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["case_id"],"current")
        self.assertIn("11 days",result[0]["text"])
        allowed.clear()
        self.assertEqual(client.get("/api/home/agent-dashboard").status_code,403)
        self.assertEqual(client.get("/api/home/briefing").status_code,403)


if __name__=="__main__":
    unittest.main()
