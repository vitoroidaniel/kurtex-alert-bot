"""Synthetic PostgreSQL read workload; never uses production data or URLs."""
from concurrent.futures import ThreadPoolExecutor
import json
import math
import statistics
import time
import uuid

from psycopg import sql
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.postgres_case_reader import PostgresCaseReader
from backend.infrastructure.validation_probe import settings

CASE_COUNT = 50_000
CLIENT_COUNTS = (10, 20, 30, 50)
PAGES_PER_CLIENT = 5
PAGE_SIZE = 50


def run():
    url, _, private = settings()
    schema = "kurtex_domain_" + uuid.uuid4().hex
    cases = sql.Identifier(schema, "cases")
    with Postgres(url, private_only=private, max_size=12) as pg:
        with pg.transaction() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            conn.execute(sql.SQL("CREATE TABLE {} (id text PRIMARY KEY,status text NOT NULL,data_json text NOT NULL)").format(cases))
            conn.execute(sql.SQL("""
                INSERT INTO {} (id,status,data_json)
                SELECT id, status, jsonb_build_object('id',id,'status',status,'amount','120.50')::text
                FROM (SELECT 'synthetic-' || lpad(i::text,6,'0') AS id,
                             CASE WHEN mod(i,2)=0 THEN 'reported' ELSE 'closed' END AS status
                      FROM generate_series(1,%s) AS n(i)) AS fixture
            """).format(cases), (CASE_COUNT,))
            conn.execute(sql.SQL('CREATE INDEX ON {} (id COLLATE "C")').format(cases))
            conn.execute(sql.SQL('CREATE INDEX ON {} (status,id COLLATE "C")').format(cases))
            conn.execute(sql.SQL("ANALYZE {}").format(cases))
        try:
            reader = PostgresCaseReader(pg, schema)
            def agent(index):
                after = "synthetic-" + str(index * 900).zfill(6)
                previous = after
                elapsed = []
                for _ in range(PAGES_PER_CLIENT):
                    t = time.perf_counter()
                    page = reader.page(after=after, limit=PAGE_SIZE, status="reported")
                    elapsed.append((time.perf_counter() - t) * 1000)
                    assert len(page["cases"]) == PAGE_SIZE and page["next_cursor"]
                    ids = [c["id"] for c in page["cases"]]
                    assert len(set(ids)) == PAGE_SIZE and ids == sorted(ids)
                    assert ids[0] > previous and all(c["status"] == "reported" for c in page["cases"])
                    previous = ids[-1]
                    after = page["next_cursor"]
                    assert after == previous
                return elapsed
            reports = []
            for clients in CLIENT_COUNTS:
                start = time.perf_counter()
                with ThreadPoolExecutor(max_workers=clients) as pool:
                    samples = sorted(t for group in pool.map(agent, range(clients)) for t in group)
                duration = time.perf_counter() - start
                with pg.transaction(read_only=True) as conn:
                    assert conn.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(cases)).fetchone()["n"] == CASE_COUNT
                reports.append({
                    "concurrent_clients": clients,
                    "requests": len(samples),
                    "rows_per_page": PAGE_SIZE,
                    "p50_ms": round(statistics.median(samples), 2),
                    "p95_ms": round(samples[math.ceil(0.95 * len(samples)) - 1], 2),
                    "max_ms": round(samples[-1], 2),
                    "wall_seconds": round(duration, 3),
                    "read_integrity_verified": True,
                })
            return {"synthetic_cases": CASE_COUNT, "workloads": reports,
                    "scope": "isolated PostgreSQL reader; not end-to-end API or production"}
        finally:
            with pg.transaction() as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    print("[SYNTHETIC READ BENCHMARK] " + json.dumps(run(), sort_keys=True), flush=True)
