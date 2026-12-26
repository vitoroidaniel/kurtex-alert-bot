"""The way from the stopped application to an open PostgreSQL database, with synthetic data."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

from backend.infrastructure import final_bundle_builder as builder
from backend.infrastructure import final_import_coordinator as coordinator
from backend.infrastructure.final_bundle_rehearsal import bundle

RELEASE = "b" * 40
REVIEW = "synthetic review 1"


def old_volume(folder):
    """(volume, push database) as the stopped application leaves them."""
    made, _ = bundle(folder / "made")
    volume = folder / "volume"
    volume.mkdir()
    for path in made.iterdir():
        if path.name in ("mobile", "manifest.json", "database-manifest.json", "media-manifest.json", "volume-inventory.json", "freeze-receipt.json", "cutover-bundle.json"):
            continue
        (shutil.copytree if path.is_dir() else shutil.copyfile)(path, volume / path.name)
    (volume / "ai_settings.json").write_text('{"tone":"short"}')
    (volume / "cases.json").write_text("[]")
    (volume / "bot_runtime.json").write_text("{}")
    (volume / "workspace_uploads" / "case-1").mkdir(parents=True)
    (volume / "workspace_uploads" / "case-1" / "invoice.pdf").write_bytes(b"%PDF-original")
    push = folder / "kurtex_push.sqlite3"
    shutil.copyfile(made / "mobile" / "kurtex_push.sqlite3", push)
    return volume, push


class Folder(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(builder.discard, self.folder)
        (self.folder / "made").mkdir()
        self.volume, self.push = old_volume(self.folder)
        self.output = self.folder / "bundle"

    def build(self, **changes):
        options = dict(release_sha=RELEASE, review=REVIEW, settle=0, writers_stopped=True, deployments_drained=True)
        return builder.build(self.volume, self.push, self.output, **{**options, **changes})


class BundleBuilderTests(Folder):
    def test_makes_a_sealed_bundle_that_the_import_accepts(self):
        before = builder.volume(self.volume)
        digest, ident, summary = self.build()
        accepted, _, databases = coordinator.inspect_bundle(self.output, digest)
        self.assertEqual((accepted["import_id"], accepted["release_sha"]), (ident, RELEASE))
        self.assertEqual(databases["database_count"], summary["databases"])
        self.assertTrue(coordinator.sealed(self.output))
        self.assertEqual(builder.volume(self.volume), before)
        files = json.loads((self.output / "volume-inventory.json").read_text())["files"]
        self.assertEqual(files["workspace_uploads/case-1/invoice.pdf"]["use"], "workspace_original")
        self.assertEqual(files["issue_summaries.json"], {"absent": True})
        self.assertEqual((self.output / "ai_settings.json").read_text(), '{"tone":"short"}')
        self.assertFalse((self.output / "workspace_uploads").exists())

    def test_a_copy_that_can_be_written_is_not_sealed(self):
        self.build()
        (self.output / "volume-inventory.json").chmod(0o644)
        self.assertFalse(coordinator.sealed(self.output))

    def test_an_unknown_file_stops_the_build_until_it_is_named(self):
        (self.volume / "mystery.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "mystery.json"):
            self.build()
        self.assertFalse(self.output.exists())
        with self.assertRaisesRegex(ValueError, "absent or already known"):
            self.build(archive_only=["mystery.json", "cases.json"])
        self.build(archive_only=["mystery.json"])

    def test_an_unknown_database_stops_the_build(self):
        shutil.copyfile(self.push, self.volume / "new_store.sqlite3")
        with self.assertRaisesRegex(ValueError, "new_store.sqlite3"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_a_running_writer_is_noticed(self):
        def write(_):
            (self.volume / "ai_settings.json").write_text('{"tone":"long"}')
        with patch.object(builder.time, "sleep", write), self.assertRaisesRegex(RuntimeError, "still running"):
            self.build()
        copy = shutil.copytree

        def write_during_copy(*args, **options):
            write(None)
            return copy(*args, **options)
        (self.volume / "ai_settings.json").write_text('{"tone":"short"}')
        with patch.object(builder.shutil, "copytree", write_during_copy), self.assertRaisesRegex(RuntimeError, "still running"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_the_operator_has_to_confirm(self):
        for change in ({"writers_stopped": False}, {"deployments_drained": False}, {"review": " "}, {"release_sha": "main"}):
            with self.subTest(change), self.assertRaises(ValueError):
                self.build(**change)
        with patch.dict(os.environ, {"KURTEX_MAINTENANCE_MODE": "off"}), self.assertRaises(RuntimeError):
            builder.main()

    def test_nothing_existing_is_replaced(self):
        self.output.mkdir()
        (self.output / "keep").write_text("x")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.build()
        self.assertEqual((self.output / "keep").read_text(), "x")


@unittest.skipUnless(os.getenv("KURTEX_LOCAL_TEST_PG"), "a PostgreSQL server on this machine is required")
class CutoverTests(Folder):
    def test_import_roles_evidence_and_opening(self):
        import psycopg
        from psycopg import sql
        from backend.infrastructure.native_release_gate import verify_release
        from backend.infrastructure.postgres import Postgres
        from backend.infrastructure.release_evidence import VERIFIED, Evidence
        from backend.infrastructure.release_roles import group_names, provision
        from tests.native_app_fixture import Restricted
        admin = os.environ["KURTEX_LOCAL_TEST_PG"]
        self.assertIn(urlsplit(admin).hostname, ("127.0.0.1", "::1"))
        digest, ident, _ = self.build()
        name = "kurtex_live_" + ident
        url = urlunsplit(urlsplit(admin)._replace(path="/" + name))
        opened = coordinator.fresh_database

        @contextmanager
        def local_database(address, import_id, *, ci=False):
            # The same steps on this machine instead of Railway's private network.
            real = coordinator.urlsplit(address)
            with patch.object(coordinator, "urlsplit", return_value=real._replace(netloc="u:p@db.railway.internal")):
                with opened(address, import_id, ci=ci) as target:
                    yield target
        try:
            with patch.object(coordinator, "fresh_database", local_database), \
                    patch.dict(os.environ, {"KURTEX_RUNTIME": "final-import", "KURTEX_MAINTENANCE_MODE": "on"}):
                report = coordinator.run(admin, self.output, digest)
            self.assertTrue(report["write_frozen"])
            self.assertEqual(report["legacy_documents"]["ai-settings"], "verified_file_imported")
            with Postgres(url, max_size=2) as pg:
                evidence = Evidence(pg, ident, digest, RELEASE)
                with self.assertRaisesRegex(RuntimeError, "not the import"):
                    Evidence(pg, ident, digest, "c" * 40).status()
                with self.assertRaisesRegex(RuntimeError, "not imported yet"):
                    evidence.push(REVIEW)
                with pg.transaction() as conn:
                    conn.execute("SET TRANSACTION READ WRITE")
                    receipt = sql.Identifier("kurtex_push_" + ident, "import_receipt")
                    conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier("kurtex_push_" + ident)))
                    conn.execute(sql.SQL("CREATE TABLE {}(id integer PRIMARY KEY,source_sha256 text,manifest_sha256 text,report jsonb)").format(receipt))
                    conn.execute(sql.SQL("INSERT INTO {} VALUES(1,%s,%s,%s::jsonb)").format(receipt),
                                 (report["mobile_push_snapshot_sha256"], digest, json.dumps({"exact_rows_verified": True, "source_unchanged": True})))
                with self.assertRaisesRegex(RuntimeError, "Not verified yet"):
                    evidence.activate(REVIEW)
                with self.assertRaises(ValueError):
                    evidence.record("write_frozen", REVIEW)
                with self.assertRaises(ValueError):
                    evidence.record(VERIFIED[0], "ok")
                evidence.push(REVIEW)
                self.assertGreater(evidence.contracts(REVIEW)["api_writes"], 100)
                for check in VERIFIED:
                    status = evidence.record(check, REVIEW)
                self.assertEqual(status["open"], ["application_ready"])
                with self.assertRaisesRegex(RuntimeError, "permission group"):
                    evidence.activate(REVIEW)
                provision(pg, ident, digest)
                self.assertEqual(evidence.activate(REVIEW)["open"], [])
                with self.assertRaisesRegex(RuntimeError, "already active"):
                    evidence.record(VERIFIED[0], REVIEW)
            with Postgres(url, max_size=2) as pg:
                api = Restricted(pg, group_names(ident)["api"])
                writes = verify_release(api, ident, digest, RELEASE)
                self.assertGreater(len(writes), 100)
                evidence = Evidence(pg, ident, digest, RELEASE)
                self.assertEqual(evidence.withdraw(VERIFIED[0], "a failed test")["open"], ["application_ready", VERIFIED[0]])
                with self.assertRaisesRegex(RuntimeError, "incomplete"):
                    verify_release(api, ident, digest, RELEASE)
        finally:
            with psycopg.connect(admin, autocommit=True) as conn:
                conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
                for role in group_names(ident).values():
                    conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


if __name__ == "__main__":
    unittest.main()
