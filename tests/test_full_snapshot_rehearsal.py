import unittest
from backend.infrastructure.full_snapshot_rehearsal import preflight
from backend.infrastructure.ai_domain_migration import SOURCES
from backend.infrastructure.auxiliary_domain_migration import SOURCES as AUXILIARY_SOURCES


class SnapshotCoverageTests(unittest.TestCase):
    def report(self):
        return {"databases": [{"name": n} for n in
                ("kurtex.sqlite3", "kurtex-smart-lists.sqlite3", "web_security.sqlite3", *SOURCES, *AUXILIARY_SOURCES)],
                "foreign_key_violations": 0, "manifest_verified": True}

    def test_complete_inventory(self):
        preflight(self.report())

    def test_missing_database(self):
        report = self.report()
        report["databases"].pop()
        with self.assertRaises(ValueError):
            preflight(report)

    def test_unknown_database(self):
        report = self.report()
        report["databases"].append({"name": "unmapped.sqlite3"})
        with self.assertRaises(ValueError):
            preflight(report)

    def test_unverified_manifest(self):
        report = self.report()
        report["manifest_verified"] = False
        with self.assertRaises(ValueError):
            preflight(report)

    def test_foreign_key_violation(self):
        report = self.report()
        report["foreign_key_violations"] = 1
        with self.assertRaises(ValueError):
            preflight(report)

    def test_recovery_copies_are_not_authoritative(self):
        report = self.report()
        tables = [{"name": n, "kind": "table"} for n in ("cases", "users", "meta")]
        report["databases"].append({"name": ".before-unit-tags-test_001.sqlite3", "tables": tables})
        preflight(report)
        report["databases"].pop(0)
        with self.assertRaisesRegex(ValueError, "missing=kurtex.sqlite3"):
            preflight(report)

    def test_misnamed_or_unrelated_archive_is_rejected(self):
        for name in (".before-unit-tags-test_001.sqlite3", ".before-unit-tags-other.sqlite3"):
            report = self.report()
            report["databases"].append({"name": name, "tables": []})
            with self.assertRaises(ValueError):
                preflight(report)
