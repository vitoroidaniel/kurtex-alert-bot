import json
import unittest
from scripts.phase2_recovery_cleanup import fixture_case,fixture_user,BASE
from backend.database.repositories.ai_budget import _admit
import sqlite3

class Phase2CloseoutTests(unittest.TestCase):
    def test_exact_fixture_markers(self):
        cid="stg-capacity-v2-00001"
        self.assertTrue(fixture_case(cid,json.dumps({"id":cid,"synthetic_dataset":"staging-capacity-v2"})))
        self.assertFalse(fixture_case(cid,json.dumps({"id":cid})))
        self.assertFalse(fixture_case("real",json.dumps({"id":"real","synthetic_dataset":"staging-capacity-v2"})))
        self.assertTrue(fixture_user(BASE,'{"synthetic_staging":true}'))
        self.assertFalse(fixture_user(7,'{"synthetic_staging":true}'))
        self.assertFalse(fixture_user(BASE,'{}'))

    def test_budget_boundary(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE ai_budget(actor TEXT,category TEXT,ts INTEGER)")
            self.assertTrue(_admit(db,"a","chat",1,2,60,100))
            self.assertFalse(_admit(db,"a","chat",1,2,60,101))
            self.assertTrue(_admit(db,"b","chat",1,2,60,101))
            self.assertFalse(_admit(db,"c","chat",1,2,60,102))
            self.assertTrue(_admit(db,"a","chat",1,2,60,161))
