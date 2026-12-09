import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from backup_start import snapshot, digest

class BackupTests(unittest.TestCase):
    def test_live_wal_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.sqlite3"
            target = Path(tmp) / "backup.sqlite3"
            with closing(sqlite3.connect(source)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE cases (amount TEXT)")
                db.execute("INSERT INTO cases VALUES ('123.45')")
                db.commit()
                snapshot(source, target)
                with closing(sqlite3.connect(target)) as restored:
                    self.assertEqual(restored.execute("SELECT amount FROM cases").fetchone(), ("123.45",))
                    self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(len(digest(target)), 64)
                self.assertFalse(Path(str(target) + "-wal").exists())

if __name__ == "__main__":
    unittest.main()
