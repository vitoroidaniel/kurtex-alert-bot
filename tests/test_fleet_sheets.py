import os
import tempfile
import unittest
from unittest.mock import patch
from backend.storage import fleet_sheets_store as s

class FleetSheetsTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.env=patch.dict(os.environ,{"DATA_DIR":self.tmp.name})
        self.env.start()
        self.sid=s.create("Recall","1")
        self.meta=s.detail(self.sid,0,20)["sheet"]
        self.cols=self.meta["columns"]
    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()
    def op(self,body,manager=True):
        return s.mutate(self.sid,body,"1",manager)
    def test_conflicts_and_filter(self):
        col=self.cols[0]["id"]
        self.op({"op":"import","rows":[{col:"R128"},{col:"R129"}]})
        d=s.detail(self.sid,0,10,"R129")
        self.assertEqual(d["total"],1)
        r=d["rows"][0]
        self.op({"op":"cell","row":r["id"],"column":col,"value":"R130","revision":r["revision"]})
        with self.assertRaises(s.Conflict):
            self.op({"op":"cell","row":r["id"],"column":col,"value":"R131","revision":r["revision"]})
        self.assertEqual(s.detail(self.sid,0,10,"R130")["total"],1)
    def test_rules_comments_and_files(self):
        a,b=[c["id"] for c in self.cols if c["type"]=="checkbox"]
        self.op({"op":"settings","revision":1,"settings":{"views":[],"rules":[{"source":a,"target":b}]}})
        self.op({"op":"row","values":{a:True}})
        r=s.detail(self.sid,0,10)["rows"][0]
        self.assertTrue(r["values"][b])
        s.add_comment(self.sid,r["id"],"1","hello")
        s.add_file(self.sid,r["id"],"1","test.txt",b"hello")
        d=s.row_details(self.sid,r["id"])
        self.assertEqual(d["comments"][0]["message"],"hello")
        self.assertEqual(s.get_file(self.sid,r["id"],d["files"][0]["id"]),("test.txt",b"hello"))
    def test_manager_and_validation(self):
        with self.assertRaises(PermissionError):
            self.op({"op":"archive","revision":1},False)
        with self.assertRaises(ValueError):
            self.op({"op":"row","values":{self.cols[3]["id"]:"true"}})
        self.assertEqual(s.detail(self.sid,0,10)["total"],50)
    def test_calculated_columns(self):
        self.op({"op":"column","revision":1,"name":"A","type":"number"})
        self.op({"op":"column","revision":2,"name":"B","type":"number"})
        cols=s.detail(self.sid,0,10)["sheet"]["columns"]
        a,b=cols[-2]["id"],cols[-1]["id"]
        self.op({"op":"column","revision":3,"name":"Total","type":"formula","formula":{"op":"sum","a":a,"b":b}})
        self.op({"op":"row","values":{a:2,b:3}})
        d=s.detail(self.sid,0,10)
        self.assertEqual(d["rows"][0]["values"][d["sheet"]["columns"][-1]["id"]],5)
        self.assertNotIn(d["sheet"]["columns"][-1]["id"],d["rows"][0]["stored_values"])
    def test_blank_rows_and_paste(self):
        d=s.detail(self.sid,0,100)
        self.assertEqual(d["total"],50)
        self.assertTrue(all(not r["stored_values"] for r in d["rows"]))
        r=d["rows"][0]; c=self.cols[0]["id"]
        self.op({"op":"paste","edits":[{"row":r["id"],"column":c,"revision":r["revision"],"value":"R128"}]})
        r=s.detail(self.sid,0,100)["rows"][0]
        self.op({"op":"style","row":r["id"],"column":c,"revision":r["revision"],"style":{"bold":True,"fill":"green"}})
        self.assertTrue(s.detail(self.sid,0,100)["rows"][0]["styles"][c]["bold"])
        self.op({"op":"add_rows","count":50})
        self.assertEqual(s.detail(self.sid,0,100)["total"],100)
