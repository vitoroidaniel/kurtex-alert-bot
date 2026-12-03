"""Import cases from a verified Phase 1 offline bundle into a NEW candidate schema.

Only case payloads and their four child collections are migrated here.
Never changes SQLite, existing PostgreSQL schemas, or application routing.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from backend.storage.postgres_cases import CaseRepository, canonical, COLLECTIONS
from scripts.phase1_backup import verify, offline_root


def import_cases(bundle, database, dsn, schema):
    root = offline_root(bundle)
    verify(root)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest["entries"].get(database, {}).get("kind") != "sqlite":
        raise ValueError("Select a verified SQLite member of the bundle")
    path = (root / "data" / database).resolve(strict=True)
    if root / "data" not in path.parents:
        raise ValueError("Database must belong to the bundle")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as source:
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite integrity failure")
        if source.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("SQLite foreign key failure")
        total = 0
        children = dict.fromkeys(COLLECTIONS, 0)
        with CaseRepository(dsn, schema) as repo, repo.transaction() as target:
            repo.initialize(target)
            for case_id, payload in source.execute("SELECT id,data_json FROM cases ORDER BY id"):
                case = json.loads(payload)
                if not isinstance(case, dict) or case.get("id") != case_id:
                    raise ValueError("Case identity mismatch")
                repo.insert(target, case)
                total += 1
                for key in COLLECTIONS:
                    children[key] += len(case.get(key) or [])
            # Verify each original payload and every child, not just totals.
            for case_id, payload in source.execute("SELECT id,data_json FROM cases ORDER BY id"):
                case = json.loads(payload)
                row = target.execute("SELECT payload FROM cases WHERE id=%s", (case_id,)).fetchone()
                if not row or canonical(row[0]) != canonical(case):
                    raise RuntimeError("Case reconciliation mismatch")
                actual = target.execute("""SELECT collection,ordinal,payload FROM case_children
                    WHERE case_id=%s ORDER BY collection,ordinal""", (case_id,))
                expected = ((key, i, item) for key in sorted(COLLECTIONS)
                            for i, item in enumerate(case.get(key) or []))
                from itertools import zip_longest
                for a, b in zip_longest(actual, expected):
                    if a is None or b is None or canonical(a) != canonical(b):
                        raise RuntimeError("Case child reconciliation mismatch")
            if target.execute("SELECT count(*) FROM cases").fetchone()[0] != total:
                raise RuntimeError("Case count mismatch")
            if target.execute("SELECT count(*) FROM case_children").fetchone()[0] != sum(children.values()):
                raise RuntimeError("Child count mismatch")
            # Verify the immutable input once more before publishing the transaction.
            verify(root)
    return {"verified": True, "schema": schema, "cases": total, "children": children,
            "scope": "Candidate case data only; no live routing or other stores migrated"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle")
    parser.add_argument("--database", default="kurtex.sqlite3")
    parser.add_argument("--schema", required=True)
    args = parser.parse_args()
    dsn = os.getenv("KURTEX_REHEARSAL_DATABASE_URL")
    if not dsn:
        parser.error("KURTEX_REHEARSAL_DATABASE_URL is required")
    try:
        print(json.dumps(import_cases(args.bundle, args.database, dsn, args.schema), indent=2))
    except Exception as exc:
        print(json.dumps({"verified": False, "error_type": type(exc).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
