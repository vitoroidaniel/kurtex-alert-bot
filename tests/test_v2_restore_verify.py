import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from scripts.v2_restore_verify import rehearse, verify_workspace_files

class V2RestoreTests(unittest.TestCase):
    def test_restore_preserves_rows_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            backup=root/"backup.sqlite3"
            restore=root/"restore.sqlite3"
            with closing(sqlite3.connect(backup)) as conn, conn:
                conn.execute("CREATE TABLE cases(id TEXT PRIMARY KEY, payload TEXT)")
                conn.execute("INSERT INTO cases VALUES(?,?)",("a","original"))
            result=rehearse(backup,restore)
            self.assertTrue(result["verified"])
            self.assertEqual(result["restored"]["counts"],{"cases":1})
            with self.assertRaises(ValueError):
                rehearse(backup,restore)

    def test_workspace_restore_compares_every_relative_path_and_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, restored = Path(tmp) / "source", Path(tmp) / "restored"
            for tree in (source, restored):
                (tree / "case").mkdir(parents=True)
                (tree / "case" / "invoice.pdf").write_bytes(b"example invoice")
            report = verify_workspace_files(source, restored)
            self.assertEqual(report["files"], 1)
            self.assertEqual(report["bytes"], len(b"example invoice"))
            (restored / "case" / "invoice.pdf").write_bytes(b"changed invoice")
            with self.assertRaisesRegex(RuntimeError, "file reconciliation failed"):
                verify_workspace_files(source, restored)
