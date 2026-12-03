import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import uuid

from psycopg import connect, sql
from backend.storage.postgres_cases import CaseRepository, Conflict
from scripts.phase1_backup import create
from scripts.phase2_import_cases import import_cases


@unittest.skipUnless(os.getenv("KURTEX_TEST_POSTGRES_URL"),
                     "Dedicated PostgreSQL test database required")
class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.dsn = os.environ["KURTEX_TEST_POSTGRES_URL"]
        self.schema = "kurtex_candidate_test_" + uuid.uuid4().hex[:12]
        self.addCleanup(self.drop_schema)

    def drop_schema(self):
        with connect(self.dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def initialize(self, repo):
        with repo.transaction() as conn:
            repo.initialize(conn)
            repo.insert(conn, {"id": "a", "status": "open", "agent_id": None,
                               "opened_at": "2026-01-01T00:00:00+00:00",
                               "workspace_notes": [{"id": "n", "text": "fixture"}]})
            repo.insert(conn, {"id": "b", "status": "open", "agent_id": None,
                               "opened_at": "2026-01-01T00:00:00+00:00"})

    @staticmethod
    def claim(repo, agent, op):
        return repo.claim("a", agent_id=agent, agent_name="Agent", agent_username=None,
                          actor_id=str(agent), operation_id=op, expected_revision=1,
                          assigned_at="2026-01-01T00:01:00+00:00")

    def test_keyset_and_idempotent_claim(self):
        with CaseRepository(self.dsn, self.schema) as repo:
            self.initialize(repo)
            first = repo.page(limit=1)
            second = repo.page(limit=1, before=first["next_cursor"])
            self.assertEqual([first["items"][0]["id"], second["items"][0]["id"]], ["b", "a"])
            self.assertIsNone(second["next_cursor"])
            self.assertFalse(self.claim(repo, 1, "op")["replayed"])
            self.assertTrue(self.claim(repo, 1, "op")["replayed"])
            self.assertEqual(repo.get("a")["revision"], 2)
            with self.assertRaises(Conflict):
                self.claim(repo, 2, "other")
            with repo.transaction() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM case_outbox").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT count(*) FROM case_mutations").fetchone()[0], 1)
            with self.assertRaises(Conflict):
                repo.claim("a", agent_id=1, agent_name="Different", agent_username=None,
                           actor_id="1", operation_id="op", expected_revision=1,
                           assigned_at="2026-01-01T00:01:00+00:00")

    def test_concurrent_claim(self):
        with CaseRepository(self.dsn, self.schema) as repo:
            self.initialize(repo)
            barrier = threading.Barrier(2, timeout=5)
            def run(agent):
                barrier.wait()
                try:
                    return self.claim(repo, agent, "op")["revision"]
                except Conflict:
                    return None
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(run, [1, 2]))
            self.assertEqual(results.count(2), 1)
            self.assertEqual(results.count(None), 1)
            with repo.transaction() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM case_outbox").fetchone()[0], 1)

    def make_bundle(self, root, cases):
        source = root / "offline"
        source.mkdir()
        with sqlite3.connect(source / "kurtex.sqlite3") as conn:
            conn.execute("CREATE TABLE cases(id TEXT PRIMARY KEY,data_json TEXT NOT NULL)")
            conn.executemany("INSERT INTO cases VALUES(?,?)",
                             [(case["id"], json.dumps(case)) for case in cases])
        bundle = root / "bundle"
        create(source, bundle)
        return bundle

    def test_import_preserves_case_children_and_refuses_overwrite(self):
        case = {"id": "a", "status": "reported", "amount": "12.34",
                "workspace_notes": [{"id": "n", "text": "hello"}],
                "media": [{"file_id": "telegram-id"}], "custom": {"x": True}}
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self.make_bundle(Path(tmp), [case])
            result = import_cases(bundle, "kurtex.sqlite3", self.dsn, self.schema)
            self.assertEqual(result["cases"], 1)
            self.assertEqual(result["children"]["media"], 1)
            with CaseRepository(self.dsn, self.schema) as repo:
                self.assertEqual(repo.get("a")["case"], case)
            with self.assertRaises(Exception):
                import_cases(bundle, "kurtex.sqlite3", self.dsn, self.schema)

    def test_duplicate_request_rolls_back_entire_candidate(self):
        cases = [{"id": name, "created_by_id": 1, "workspace_request_id": "duplicate"}
                 for name in ("a", "b")]
        with tempfile.TemporaryDirectory() as tmp:
            bundle = self.make_bundle(Path(tmp), cases)
            with self.assertRaises(Exception):
                import_cases(bundle, "kurtex.sqlite3", self.dsn, self.schema)
            with connect(self.dsn) as conn:
                self.assertIsNone(conn.execute("SELECT to_regnamespace(%s)", (self.schema,)).fetchone()[0])

    def test_existing_schema_never_overwritten(self):
        with CaseRepository(self.dsn, self.schema) as repo:
            self.initialize(repo)
            with self.assertRaises(Exception):
                with repo.transaction() as conn:
                    repo.initialize(conn)
            self.assertIsNotNone(repo.get("a"))
