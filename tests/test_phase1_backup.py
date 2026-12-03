import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.phase1_backup import create, inventory, verify


class PhaseOneBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "offline"
        self.source.mkdir()
        self.bundle = self.root / "bundle"
        for name in ("kurtex.sqlite3", "knowledge.db"):
            with sqlite3.connect(self.source / name) as db:
                db.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, body TEXT)")
                db.execute("INSERT INTO sample VALUES (1, 'example')")
        (self.source / "settings.json").write_text('{"version":1}', encoding="utf-8")
        (self.source / "uploads").mkdir()
        (self.source / "uploads" / "invoice.pdf").write_bytes(b"fixture")

    def test_multiple_stores(self):
        result = create(self.source, self.bundle)
        self.assertTrue(result["verified"])
        self.assertEqual(result["counts"], {"sqlite": 2, "json": 1, "file": 1})
        self.assertEqual(verify(self.bundle), result)
        self.assertTrue((self.source / "kurtex.sqlite3").exists())

    def test_tampered_file_rejected(self):
        create(self.source, self.bundle)
        (self.bundle / "data" / "uploads" / "invoice.pdf").write_bytes(b"modified")
        with self.assertRaises(RuntimeError):
            verify(self.bundle)

    def test_unexpected_file_rejected(self):
        create(self.source, self.bundle)
        (self.bundle / "unexpected").touch()
        with self.assertRaises(RuntimeError):
            verify(self.bundle)

    def test_no_overwrite(self):
        create(self.source, self.bundle)
        with self.assertRaises(ValueError):
            create(self.source, self.bundle)

    def test_orphan_wal_rejected(self):
        (self.source / "unknown.sqlite3-wal").touch()
        with self.assertRaises(ValueError):
            inventory(self.source)

    def test_corrupt_database_rejected(self):
        (self.source / "corrupt.sqlite3").write_bytes(b"not a database")
        with self.assertRaises(ValueError):
            create(self.source, self.bundle)

    def test_incomplete_manifest_rejected(self):
        self.bundle.mkdir()
        with self.assertRaises(ValueError):
            verify(self.bundle)

    def test_live_mount_rejected(self):
        from scripts.phase1_backup import offline_root
        with self.assertRaises((ValueError, FileNotFoundError)):
            offline_root("/app/data")

    def test_nested_destination_rejected(self):
        with self.assertRaises(ValueError):
            create(self.source, self.source / "backup")

    def test_manifest_path_traversal_rejected(self):
        create(self.source, self.bundle)
        manifest = self.bundle / "manifest.json"
        data = json.loads(manifest.read_text())
        data["entries"]["../escape"] = data["entries"].pop("settings.json")
        manifest.write_text(json.dumps(data))
        with self.assertRaises(RuntimeError):
            verify(self.bundle)
