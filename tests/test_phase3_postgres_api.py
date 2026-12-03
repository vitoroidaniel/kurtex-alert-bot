"""Isolated, authenticated Flask integration test using native PostgreSQL.
Never point this test at a deployed database. Runs in its own CI process.
"""
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import patch


@unittest.skipUnless(os.environ.get("KURTEX_TEST_POSTGRES_URL"), "Dedicated PostgreSQL CI only")
class PostgresAPIIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict
        url = os.environ["KURTEX_TEST_POSTGRES_URL"]
        info = conninfo_to_dict(url)
        if info.get("dbname") != "kurtex_test" or info.get("host") not in ("localhost", "127.0.0.1", "::1"):
            raise RuntimeError("Integration test requires a dedicated local kurtex_test database")
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {
            "DATA_DIR": tmp.name, "KURTEX_CORE_STORAGE": "postgres",
            "KURTEX_AUX_STORAGE": "postgres", "KURTEX_RUNTIME_DATABASE_URL": url,
            "KURTEX_PARTS_DATABASE_URL": url, "API_SESSION_SECRET": "isolated-ci-only",
            "BOT_TOKEN": "", "CLOUDFLARE_ACCOUNT_ID": "", "CLOUDFLARE_API_TOKEN": "",
        })
        env.start()
        cls.addClassCleanup(env.stop)
        from backend.storage.postgres_core_schema import SCHEMA
        from backend.storage.postgres_aux import SPECS
        schemas = ("kurtex_core", *SPECS, "kurtex_runtime", "kurtex_catalog")
        with psycopg.connect(url) as raw:
            for schema in schemas:
                if raw.execute("SELECT to_regnamespace(%s)", (schema,)).fetchone()[0]:
                    raise RuntimeError("Integration test refuses existing schema: " + schema)
            for schema, ddl in [("kurtex_core", SCHEMA), *[(k, v[2]) for k, v in SPECS.items()]]:
                raw.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
                raw.execute(sql.SQL("SET LOCAL search_path TO {},pg_catalog").format(sql.Identifier(schema)))
                for statement in ddl.split(";"):
                    if statement.strip():
                        raw.execute(statement)
                raw.execute("""CREATE TABLE migration_receipt(
                    version integer PRIMARY KEY, counts jsonb NOT NULL DEFAULT '{}'::jsonb,
                    backup_key text, completed_at timestamptz NOT NULL DEFAULT now())""")
                raw.execute("INSERT INTO migration_receipt(version) VALUES(1)")
        def cleanup():
            with psycopg.connect(url) as raw:
                for schema in reversed(schemas):
                    raw.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        cls.addClassCleanup(cleanup)
        from backend.storage import postgres_auth, postgres_parts_catalog, postgres_runtime
        postgres_auth.initialize(tmp.name)
        postgres_parts_catalog.pool()
        cls.addClassCleanup(postgres_parts_catalog.pool().close)
        cls.addClassCleanup(postgres_runtime.pool().close)
        from backend.database.migrations import apply_migrations
        apply_migrations()
        from backend.storage.user_store import add_user
        from backend.database.transactions import core_transaction
        from backend.database.repositories.case_writes import persist_case
        cls.agents = list(range(900001, 900051))
        cls.case_count = 1000 + len(cls.agents)
        cls.developer = 900099
        for uid in cls.agents:
            if not add_user(uid, "CI Agent " + str(uid), "ci" + str(uid), "agent"):
                raise RuntimeError("Cannot seed agent")
        if not add_user(cls.developer, "CI Developer", "cidev", "developer"):
            raise RuntimeError("Cannot seed developer")
        stamp = datetime.now(timezone.utc).isoformat()
        with core_transaction(write=True) as conn:
            for i in range(cls.case_count):
                uid = cls.agents[i % len(cls.agents)]
                active = i < len(cls.agents)
                persist_case(conn, {
                    "id": f"ci-case-{i:04d}", "status": "reported" if active else "closed",
                    "source": "workspace", "agent_id": uid, "agent_name": "CI Agent " + str(uid),
                    "opened_at": stamp, "reported_at": stamp, "updated_at": stamp,
                    "closed_at": None if active else stamp, "board_stage": "monitoring",
                    "unit_number": f"CI-{i:04d}", "vehicle_type": "truck", "issue_text": "CI fixture",
                    "description": "CI fixture", "report_driver": "Fixture",
                    "board_rank": float(i), "report_data": {"issue_text": "CI fixture"},
                }, event_type="created")
        capacity = int(os.environ.get("KURTEX_TEST_CAPACITY_CASES", cls.case_count))
        if capacity not in (cls.case_count, 10_000, 50_000, 100_000):
            raise ValueError("Unsupported isolated capacity dataset size")
        if capacity > cls.case_count:
            with core_transaction(write=True) as conn:
                conn.execute("""
                    INSERT INTO cases(id, status, source, opened_at, closed_at, unit_number, data_json)
                    SELECT id, 'closed', 'workspace', '2026-01-01', '2026-01-02', id,
                           jsonb_build_object('id', id, 'status', 'closed',
                               'source', 'workspace', 'opened_at', '2026-01-01',
                               'closed_at', '2026-01-02', 'unit_number', id,
                               'issue_text', 'Isolated capacity fixture')::text
                    FROM (
                        SELECT 'capacity-' || n::text AS id
                        FROM generate_series(1, %s::integer) AS n
                    ) cases
                """, (capacity - cls.case_count,))
        cls.capacity = capacity
        from api.app import app
        cls.app = app
        cls.app.config.update(TESTING=True)

    def client(self, uid, role="agent"):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = {"id": uid, "first_name": "CI", "username": "ci", "role": role}
            sess["workspace_csrf"] = "ci-csrf"
        return client

    def test_authenticated_readiness_and_reads(self):
        self.assertEqual(self.app.test_client().get("/ready").status_code, 200)
        self.assertEqual(self.app.test_client().get("/api/workspace/board").status_code, 401)
        client = self.client(self.developer, "developer")
        for path in ("/api/workspace/board", "/api/cases?filter=all&lite=1&limit=5",
                     "/api/case?id=ci-case-0000&lite=1", "/api/smart-lists", "/api/parts/catalog",
                     "/api/workspace/history?limit=5"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True)[:300])

    def test_filtered_history_cursor_preserves_exact_total(self):
        client = self.client(self.developer, "developer")
        url = "/api/cases"
        query = {"filter": "all", "lite": "1", "search": "CI fixture", "limit": 2}
        response = client.get(url, query_string=query)
        self.assertEqual(response.status_code, 200)
        initial = response.json
        self.assertEqual(initial["total"], self.case_count)
        query["page_cursor"] = initial["next_cursor"]
        exact = client.get(url, query_string=query).json
        count_free = client.get(url, query_string={**query, "skip_total": "1"}).json
        self.assertEqual(exact["total"], self.case_count)
        self.assertIsNone(count_free["total"])
        self.assertEqual(exact["cases"], count_free["cases"])
        self.assertEqual(exact["next_cursor"], count_free["next_cursor"])
        self.assertTrue({c["full_id"] for c in initial["cases"]}.isdisjoint(
            c["full_id"] for c in exact["cases"]
        ))

    def test_fifty_independent_authenticated_case_writes(self):
        from backend.database.transactions import core_transaction
        ready = Barrier(len(self.agents), timeout=15)
        clients = [self.client(uid) for uid in self.agents]

        if self.capacity > self.case_count:
            start = time.perf_counter()
            response = self.client(self.developer, "developer").get(
                "/api/cases?filter=all&lite=1&limit=50&search=Isolated+capacity+fixture")
            history_ms = (time.perf_counter() - start) * 1000
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True)[:300])
            self.assertEqual(response.json["total"], self.capacity - self.case_count)
            print(f"Isolated history search: {self.capacity} cases, duration={history_ms:.1f} ms")

        def read_case(pair):
            i, client = pair
            ready.wait()
            start = time.perf_counter()
            response = client.get(f"/api/case?id=ci-case-{i:04d}&lite=1")
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True)[:300])
            return elapsed_ms

        def task(pair):
            i, client = pair
            cid = f"ci-case-{i:04d}"
            ready.wait()
            start = time.perf_counter()
            response = client.patch("/api/workspace/cases/" + cid, json={
                "action": "rank", "board_rank": 2000 + i,
            }, headers={"X-Workspace-CSRF": "ci-csrf"})
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True)[:300])
            self.assertTrue(response.json["ok"])
            return elapsed_ms

        with ThreadPoolExecutor(max_workers=len(clients)) as workers:
            reads = sorted(workers.map(read_case, enumerate(clients)))
            writes = sorted(workers.map(task, enumerate(clients)))
        p95_index = (95 * len(clients) + 99) // 100 - 1
        print(f"Isolated Flask, {len(clients)} agents, {self.capacity} cases: case read p95={reads[p95_index]:.1f} ms, "
              f"rank mutation p95={writes[p95_index]:.1f} ms")
        with core_transaction() as conn:
            rows = conn.execute("SELECT id, board_rank FROM cases WHERE id >= %s AND id < %s ORDER BY id",
                                ("ci-case-0000", f"ci-case-{len(self.agents):04d}"),).fetchall()
            self.assertEqual(rows, [(f"ci-case-{i:04d}", float(2000+i)) for i in range(len(self.agents))])
            self.assertEqual(conn.execute("SELECT count(*) FROM case_events").fetchone()[0], self.case_count + len(self.agents))
        client = self.client(self.agents[0])
        self.assertEqual(client.patch("/api/workspace/cases/ci-case-0000", json={"action": "rank", "board_rank": 999}).status_code, 403)
