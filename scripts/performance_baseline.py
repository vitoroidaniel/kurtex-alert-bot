"""Read-only Kurtex V2 SQLite baseline, intended for an offline backup.
Outputs aggregate counts, query timings, and query plans; no record content.
Usage: python -m scripts.performance_baseline /path/to/backup.sqlite3
"""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import statistics
import time

TABLES = ("cases", "case_notes", "case_attachments", "case_events",
          "notifications", "workspace_presence", "users")
QUERIES = {
    "active_board": ("SELECT data_json FROM cases WHERE status='reported' AND (closed_at IS NULL OR closed_at='') ORDER BY COALESCE(reported_at, opened_at) DESC", ()),
    "recent_history": ("SELECT id, opened_at FROM cases ORDER BY opened_at DESC, id DESC LIMIT 50", ()),
    "latest_event_cursor": ("SELECT COALESCE(MAX(id),0) FROM case_events", ()),
    "full_case_snapshot": ("SELECT data_json FROM cases ORDER BY rowid ASC", ()),
}

def measure(conn, sql, params, repeats):
    samples = []
    rows = 0
    for _ in range(repeats):
        start = time.perf_counter()
        rows = sum(1 for _ in conn.execute(sql, params))
        samples.append((time.perf_counter() - start) * 1000)
    ordered = sorted(samples)
    return {
        "rows": rows, "median_ms": round(statistics.median(samples), 2),
        "p95_ms": round(ordered[math.ceil(len(ordered)*.95)-1], 2),
        "max_ms": round(ordered[-1], 2), "samples": repeats,
        "plan": [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)],
    }

def baseline(path, repeats=5):
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = sorted({"cases", "case_events"} - tables)
        if missing:
            raise ValueError("Missing required tables: " + ", ".join(missing))
        conn.execute("BEGIN")
        counts = {name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                  for name in TABLES if name in tables}
        queries = {name: measure(conn, sql, params, repeats)
                   for name, (sql, params) in QUERIES.items()}
        return {"sqlite_version": sqlite3.sqlite_version, "database_bytes": path.stat().st_size,
                "counts": counts, "queries": queries,
                "scope": "local SQLite reads only; excludes network, JSON parsing and rendering"}

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument("--repeats", type=int, choices=range(1, 21), default=5)
    args = parser.parse_args()
    print(json.dumps(baseline(args.database, args.repeats), indent=2))
