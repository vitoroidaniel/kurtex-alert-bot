import json
import sqlite3
import unittest
from backend.storage.case_fts import install,query_tokens,available

class V2FTSTests(unittest.TestCase):
    def test_index_and_mutations(self):
        conn=sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE cases(id TEXT PRIMARY KEY,data_json TEXT NOT NULL)")
        conn.execute("INSERT INTO cases VALUES(?,?)",("a",json.dumps({"unit_number":"T-123","workspace_notes":[{"text":"air leak"}]})))
        self.assertEqual(install(conn),1)
        self.assertTrue(available(conn))
        def hits(q):
            return conn.execute("SELECT cases.id FROM cases JOIN v2_case_fts ON cases.rowid=v2_case_fts.rowid WHERE v2_case_fts MATCH ?",(query_tokens(q),)).fetchall()
        self.assertEqual(hits("air leak"),[("a",)])
        conn.execute("UPDATE cases SET data_json=? WHERE id='a'",(json.dumps({"issue_text":"coolant"}),))
        self.assertEqual(hits("air leak"),[])
        self.assertEqual(hits("coolant"),[("a",)])
        conn.execute("DELETE FROM cases WHERE id='a'")
        self.assertEqual(hits("coolant"),[])
        with self.assertRaises(ValueError):
            query_tokens("***")
