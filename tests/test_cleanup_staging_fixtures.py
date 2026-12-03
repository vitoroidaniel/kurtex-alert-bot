import json
import sqlite3
import unittest

from scripts.cleanup_staging_fixtures import clean, plan, synthetic_case


class CleanupTests(unittest.TestCase):
    def test_requires_both_prefix_and_dataset(self):
        self.assertTrue(synthetic_case("stg-load-v1-000001",{"id":"stg-load-v1-000001","synthetic_dataset":"staging-load-v1"}))
        self.assertFalse(synthetic_case("stg-load-v1-000001",{"id":"stg-load-v1-000001"}))
        self.assertFalse(synthetic_case("real",{"id":"real","synthetic_dataset":"staging-load-v1"}))
        self.assertFalse(synthetic_case("real",{"id":"real","description":"battery load test"}))

    def test_cleanup_preserves_real_records_and_user_references(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY,extra_json TEXT);
            CREATE TABLE cases(id TEXT PRIMARY KEY,data_json TEXT);
            CREATE TABLE case_notes(case_id TEXT);
            CREATE TABLE case_attachments(case_id TEXT);
            CREATE TABLE case_events(case_id TEXT);
            CREATE TABLE workspace_move_receipts(case_id TEXT);
            CREATE TABLE workspace_presence(case_id TEXT,user_id INTEGER);
            CREATE TABLE active_alerts(alert_id TEXT);
            CREATE TABLE notifications(id TEXT,data_json TEXT);
            CREATE TABLE preferences(user_id TEXT,data_json TEXT);
            CREATE TABLE kv_state(key TEXT PRIMARY KEY,data_json TEXT,version INTEGER);
            CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
            INSERT INTO users VALUES(1,'{}');
            INSERT INTO users VALUES(9001,'{"synthetic_staging":true}');
        """)
        fake="stg-capacity-v2-000001"
        real="real"
        db.executemany("INSERT INTO cases VALUES (?,?)",[
            (fake,json.dumps({"id":fake,"synthetic_dataset":"staging-capacity-v2"})),
            (real,json.dumps({"id":real,"description":"road test","agent_id":9001})),
        ])
        for table in ("case_notes","case_attachments","case_events","workspace_move_receipts"):
            db.executemany("INSERT INTO "+table+" VALUES (?)",[(fake,),(real,)])
        db.execute("INSERT INTO workspace_presence VALUES (?,?)",(fake,9001))
        db.executemany("INSERT INTO active_alerts VALUES (?)",[(fake,),(real,)])
        db.executemany("INSERT INTO notifications VALUES (?,?)",[(x,json.dumps({"case_id":x})) for x in (fake,real)])
        db.execute("INSERT INTO preferences VALUES (?,?)",("1",json.dumps({"case_reads":{fake:True,real:True}})))
        db.execute("INSERT INTO kv_state VALUES (?,?,1)",("workspace_manual_order_v1",json.dumps({"lane":[fake,real]})))
        cases,users,retained=plan(db)
        self.assertEqual((cases,users,retained),({fake},set(),{"9001"}))
        result=clean(db)
        self.assertEqual(result["removed_cases"],1)
        self.assertEqual(db.execute("SELECT id FROM cases").fetchall(),[(real,)])
        self.assertEqual(db.execute("SELECT case_id FROM case_notes").fetchall(),[(real,)])
        self.assertEqual(db.execute("SELECT id FROM notifications").fetchall(),[(real,)])
        self.assertEqual(json.loads(db.execute("SELECT data_json FROM kv_state").fetchone()[0]),{"lane":[real]})
        self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0],2)
