import sqlite3
import tempfile
import unittest
from pathlib import Path
from scripts.v2_restore_verify import rehearse

class V2RestoreTests(unittest.TestCase):
    def test_restore_preserves_rows_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            backup=root/"backup.sqlite3"
            restore=root/"restore.sqlite3"
            with sqlite3.connect(backup) as conn:
                conn.execute("CREATE TABLE cases(id TEXT PRIMARY KEY, payload TEXT)")
                conn.execute("INSERT INTO cases VALUES(?,?)",("a","original"))
            result=rehearse(backup,restore)
            self.assertTrue(result["verified"])
            self.assertEqual(result["restored"]["counts"],{"cases":1})
            with self.assertRaises(ValueError):
                rehearse(backup,restore)
