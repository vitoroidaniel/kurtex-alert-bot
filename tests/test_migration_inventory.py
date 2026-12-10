from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend.storage import migration_inventory as inv

class MigrationInventoryTests(unittest.TestCase):
    def make_snapshot(self, root):
        path=root/"kurtex.sqlite3"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript("""
                CREATE TABLE cases(id TEXT PRIMARY KEY, amount TEXT);
                CREATE TABLE notes(id TEXT PRIMARY KEY, case_id TEXT REFERENCES cases(id), body TEXT);
                CREATE INDEX notes_case_idx ON notes(case_id);
                CREATE TRIGGER notes_insert AFTER INSERT ON notes BEGIN SELECT 1; END;
                INSERT INTO cases VALUES('private-case-id','98765.43');
                INSERT INTO notes VALUES('private-note-id','private-case-id','sensitive customer data');
            """)
            conn.commit()
        other=root/"web_security.sqlite3"
        with closing(sqlite3.connect(other)) as conn:
            conn.execute("CREATE TABLE sessions(token TEXT)")
            conn.execute("INSERT INTO sessions VALUES('secret-session-token')")
            conn.commit()
        manifest=root/"manifest.json"
        manifest.write_text(json.dumps({"files":[{"name":p.name,"sha256":inv.checksum(p),"size":p.stat().st_size} for p in (path,other)]}))
        return path,other,manifest

    def test_inventory_is_read_only_and_never_exports_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path,other,manifest=self.make_snapshot(Path(folder))
            before=[inv.checksum(p) for p in (path,other)]
            result=inv.inventory(folder,manifest)
            self.assertTrue(result["manifest_verified"])
            self.assertEqual(result["database_count"],2)
            self.assertEqual(result["table_count"],3)
            self.assertEqual(result["foreign_key_violations"],0)
            notes=next(t for t in result["databases"][0]["tables"] if t["name"]=="notes")
            self.assertEqual(notes["row_count"],1)
            self.assertEqual(notes["foreign_keys"][0]["table"],"cases")
            self.assertTrue(any(x["name"]=="notes_case_idx" for x in notes["indexes"]))
            self.assertEqual(result["databases"][0]["triggers"][0]["name"],"notes_insert")
            out=json.dumps(result)
            for secret in ("private-case-id","98765.43","sensitive customer data","secret-session-token"):
                self.assertNotIn(secret,out)
            self.assertEqual(before,[inv.checksum(p) for p in (path,other)])

    def test_manifest_mismatch_and_active_database_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path,other,manifest=self.make_snapshot(Path(folder))
            with closing(sqlite3.connect(other)) as conn:
                conn.execute("INSERT INTO sessions VALUES('changed')")
                conn.commit()
            with self.assertRaisesRegex(ValueError,"checksum mismatch"):
                inv.inventory(folder,manifest)
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("INSERT INTO cases VALUES('recent','1')")
                conn.commit()
                with self.assertRaisesRegex(ValueError,"standalone verified backup"):
                    inv.inspect_database(path)

    def test_missing_file_and_corruption_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path,other,manifest=self.make_snapshot(Path(folder))
            other.unlink()
            with self.assertRaisesRegex(ValueError,"does not match"):
                inv.inventory(folder,manifest)
            path.write_bytes(b"invalid")
            with self.assertRaises(sqlite3.DatabaseError):
                inv.inspect_database(path)
