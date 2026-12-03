import json
import os
from pathlib import Path
import sqlite3
import shutil
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from psycopg import connect, sql
from backend.storage.postgres_cases import CaseRepository
from backend.storage.postgres_domains import DomainRepository
from scripts.phase1_backup import create
from scripts.phase2_import_all import migrate_all, encode_row, SmartListsConflict


class ArchiveEncodingTests(unittest.TestCase):
    def test_storage_classes_remain_distinct(self):
        row = json.loads(encode_row((None, 1, 1.0, b"\x00", "1")))
        self.assertEqual(row, [["null",None],["integer","1"],["real",float(1).hex()],
                               ["blob","AA=="],["text","1"]])


@unittest.skipUnless(os.getenv("KURTEX_TEST_POSTGRES_URL"),"Dedicated test database required")
class AllStoreMigrationTests(unittest.TestCase):
    def setUp(self):
        self.dsn = os.environ["KURTEX_TEST_POSTGRES_URL"]
        self.schema = "kurtex_candidate_test_" + uuid.uuid4().hex[:12]
        self.addCleanup(self.cleanup_schema)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.backend = self.root/"backend"
        self.dashboard = self.root/"dashboard"
        self.backend.mkdir()
        self.dashboard.mkdir()

    def cleanup_schema(self):
        with connect(self.dsn) as c:
            c.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def fixture(self, *, bad_role=False):
        with sqlite3.connect(self.backend/"kurtex.sqlite3") as c:
            c.executescript("""
                CREATE TABLE cases(id TEXT PRIMARY KEY,data_json TEXT);
                CREATE TABLE users(id INTEGER PRIMARY KEY,name TEXT,username TEXT,role TEXT,extra_json TEXT,updated_at TEXT);
                CREATE TABLE role_permissions(role TEXT PRIMARY KEY,pages_json TEXT);
                CREATE TABLE shifts(id TEXT PRIMARY KEY,name TEXT,start_time TEXT,end_time TEXT,days_json TEXT,timezone TEXT,enabled INTEGER,created_at TEXT,updated_at TEXT);
                CREATE TABLE user_shifts(user_id INTEGER,shift_id TEXT);
                CREATE TABLE notifications(id TEXT,user_key TEXT,created_at TEXT,seen INTEGER,data_json TEXT);
                CREATE TABLE preferences(user_id TEXT,data_json TEXT,updated_at TEXT);
                CREATE TABLE case_events(id INTEGER PRIMARY KEY AUTOINCREMENT,case_id TEXT);
                INSERT INTO case_events(case_id) VALUES('a');
                INSERT INTO cases VALUES('a','{"id":"a","workspace_notes":[{"id":"n"}]}');
                INSERT INTO role_permissions VALUES('agent','["cases"]');
                INSERT INTO shifts VALUES('s','Shift','08:00','16:00','[1,2]','America/Chicago',1,'','');
                INSERT INTO user_shifts VALUES(1,'s');
                INSERT INTO notifications VALUES('n','1','2026-01-01',0,'{"id":"n"}');
                INSERT INTO preferences VALUES('1','{"theme":"dark"}','');
            """)
            c.execute("INSERT INTO users VALUES(1,'Agent','agent',?,'{}','')",("unknown" if bad_role else "agent",))
        with sqlite3.connect(self.backend/"web_account_codes.sqlite3") as c:
            c.executescript("""CREATE TABLE web_codes(digest TEXT PRIMARY KEY,uid INTEGER,expires INTEGER);
                CREATE TABLE web_code_messages(chat_id INTEGER,message_id INTEGER,expires INTEGER);
                INSERT INTO web_codes VALUES('code-digest',1,1000);""")
        with sqlite3.connect(self.backend/"web_remember_grants.sqlite3") as c:
            c.executescript("""CREATE TABLE grants(digest TEXT PRIMARY KEY,uid INTEGER,expires INTEGER);
                INSERT INTO grants VALUES('grant-digest',1,1000);""")
        with sqlite3.connect(self.backend/"ai_learning.sqlite3") as c:
            c.execute("CREATE TABLE unknown(id INTEGER PRIMARY KEY,value BLOB)")
            c.execute("INSERT INTO unknown VALUES(1,?)",(b"\x00\xff",))
        with sqlite3.connect(self.dashboard/"kurtex-smart-lists.sqlite3") as c:
            c.executescript("""
                CREATE TABLE lists(id TEXT PRIMARY KEY,name TEXT,fields TEXT,archived INTEGER,created_by TEXT);
                CREATE TABLE entries(id TEXT PRIMARY KEY,list_id TEXT,values_json TEXT,updated_by TEXT,updated_at TEXT);
                CREATE TABLE entry_audit(id INTEGER PRIMARY KEY,entry_id TEXT,list_id TEXT,actor TEXT,action TEXT,values_json TEXT,created_at TEXT);
                CREATE TABLE list_appearance(list_id TEXT PRIMARY KEY,color TEXT);
                INSERT INTO lists VALUES('l','List','[]',0,'1');
                INSERT INTO entries VALUES('e1','l','{"x":1}','1','2026-01-01');
                INSERT INTO entries VALUES('e2','l','{"x":2}','1','2026-01-01');
                INSERT INTO entry_audit VALUES(7,'e1','l','1','create',NULL,'2026-01-01');
                INSERT INTO list_appearance VALUES('l','default');
            """)
        (self.backend/"legacy.json").write_text('{"fixture":true}')
        b,d=self.root/"backend-bundle",self.root/"dashboard-bundle"
        create(self.backend,b)
        create(self.dashboard,d)
        return b,d

    def test_complete_import_and_candidate_reads(self):
        b,d=self.fixture()
        result=migrate_all(b,d,self.dsn,self.schema)
        self.assertEqual(result["sqlite_databases"],5)
        self.assertEqual(result["cases"],1)
        self.assertEqual(result["typed_counts"]["smart_list_entries"],2)
        self.assertEqual(result["typed_counts"]["users"],1)
        self.assertEqual(result["json_files"],1)
        with CaseRepository(self.dsn,self.schema) as repo:
            domains=DomainRepository(repo)
            self.assertEqual(domains.user(1)["role"],"agent")
            self.assertIsNone(domains.consume_code_digest("code-digest",5,expected_uid=2))
            with ThreadPoolExecutor(max_workers=2) as ex:
                values=list(ex.map(lambda _: domains.consume_code_digest("code-digest",5),range(2)))
            self.assertCountEqual(values,[1,None])
            self.assertTrue(domains.consume_grant_digest("grant-digest",1,5))
            self.assertFalse(domains.consume_grant_digest("grant-digest",1,5))
            code=domains.issue_code(1,now=10)
            self.assertIsNone(domains.consume_code(code,expected_uid=2,now=11))
            self.assertEqual(domains.consume_code(code,expected_uid=1,now=11),1)
            self.assertIsNone(domains.consume_code(code,now=12))
            expired=domains.issue_code(1,now=20)
            self.assertIsNone(domains.consume_code(expired,now=321))
            grant=domains.issue_grant(1,now=10)
            self.assertTrue(domains.active_grant(1,grant,now=11))
            self.assertTrue(domains.consume_grant(1,grant,now=11))
            self.assertFalse(domains.active_grant(1,grant,now=12))
            grant=domains.issue_grant(1,now=13)
            domains.revoke_grant(1,grant)
            self.assertFalse(domains.active_grant(1,grant,now=14))
            domains.track_code_message(1,2,now=10)
            self.assertEqual(domains.due_code_messages(now=309),[])
            self.assertEqual(domains.due_code_messages(now=310),[(1,2)])
            domains.forget_code_message(1,2)
            self.assertEqual(domains.due_code_messages(now=311),[])
            p=domains.list_entries("l",limit=1)
            self.assertEqual(p["items"][0]["id"],"e2")
            self.assertEqual(domains.list_entries("l",limit=1,before=p["next_cursor"])["items"][0]["id"],"e1")
            with repo.transaction() as c:
                row=c.execute("SELECT payload FROM legacy_rows WHERE table_name='unknown'").fetchone()
                self.assertEqual(bytes(row[0]),encode_row((1,b"\x00\xff")))
                self.assertEqual(c.execute("SELECT count(*) FROM legacy_tables WHERE name='sqlite_sequence'").fetchone()[0],1)
                self.assertEqual(c.execute("SELECT count(*) FROM schema_migrations").fetchone()[0],2)
        with self.assertRaises(Exception):
            migrate_all(b,d,self.dsn,self.schema)

    def test_bad_role_rolls_back_whole_schema(self):
        b,d=self.fixture(bad_role=True)
        with self.assertRaises(Exception):
            migrate_all(b,d,self.dsn,self.schema)
        with connect(self.dsn) as c:
            self.assertIsNone(c.execute("SELECT to_regnamespace(%s)",(self.schema,)).fetchone()[0])

    def test_divergent_smart_list_sources_stop_import(self):
        b,d=self.fixture()
        shutil.copyfile(self.dashboard/"kurtex-smart-lists.sqlite3",
                        self.backend/"kurtex-smart-lists.sqlite3")
        with sqlite3.connect(self.backend/"kurtex-smart-lists.sqlite3") as c:
            c.execute("UPDATE lists SET name='Different' WHERE id='l'")
        b2=self.root/"backend-bundle-with-lists"
        create(self.backend,b2)
        with self.assertRaises(SmartListsConflict):
            migrate_all(b2,d,self.dsn,self.schema)
        with connect(self.dsn) as c:
            self.assertIsNone(c.execute("SELECT to_regnamespace(%s)",(self.schema,)).fetchone()[0])
