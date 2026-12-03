"""Unified offline PostgreSQL candidate import. No live routing or source writes.

All SQLite row values are retained in a private lossless archive, even tables
that have no typed runtime mapping. Physical files and legacy JSON stay in the
verified backup; their manifest entries are catalogued, not imported as data.
"""
import argparse
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from psycopg.types.json import Jsonb
from backend.storage.postgres_cases import CaseRepository
from backend.storage.postgres_domains import DDL, MAIN, SMART, CODES, GRANTS, import_domain
from scripts.phase1_backup import offline_root, verify
from scripts.phase2_import_cases import load_case_rows
from scripts.postgres_rehearsal import ident, fingerprint

ARCHIVE_DDL = (
    """CREATE TABLE legacy_sources (
        id text PRIMARY KEY, owner text NOT NULL, relative_path text NOT NULL,
        sha256 text NOT NULL, schema_json jsonb NOT NULL, UNIQUE(owner,relative_path))""",
    """CREATE TABLE legacy_tables (
        source_id text NOT NULL REFERENCES legacy_sources(id), name text NOT NULL,
        columns_json jsonb NOT NULL, row_count bigint NOT NULL, digest text NOT NULL,
        PRIMARY KEY(source_id,name))""",
    """CREATE TABLE legacy_rows (
        source_id text NOT NULL, table_name text NOT NULL, ordinal bigint NOT NULL,
        payload bytea NOT NULL, PRIMARY KEY(source_id,table_name,ordinal),
        FOREIGN KEY(source_id,table_name) REFERENCES legacy_tables(source_id,name))""",
    """CREATE TABLE legacy_files (
        owner text NOT NULL, relative_path text NOT NULL, kind text NOT NULL,
        sha256 text NOT NULL, bytes bigint NOT NULL, PRIMARY KEY(owner,relative_path))""",
)


def encode_row(row):
    """Tagged values preserve SQLite's dynamic storage classes, blobs and floats."""
    result = []
    for value in row:
        if value is None:
            result.append(["null", None])
        elif type(value) is int:
            result.append(["integer", str(value)])
        elif type(value) is float:
            result.append(["real", value.hex()])
        elif isinstance(value, bytes):
            result.append(["blob", base64.b64encode(value).decode("ascii")])
        elif isinstance(value, str):
            result.append(["text", value])
        else:
            raise TypeError("Unexpected SQLite storage class")
    return json.dumps(result, ensure_ascii=True, separators=(",",":")).encode("ascii")


def add_digest(digest, payload):
    digest.update(len(payload).to_bytes(8, "big"))
    digest.update(payload)


def archive(source, target, owner, name, metadata):
    sid = hashlib.sha256((owner + "\0" + name).encode()).hexdigest()
    schema = list(source.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
    target.execute("INSERT INTO legacy_sources VALUES (%s,%s,%s,%s,%s)",
                   (sid,owner,name,metadata["sha256"],Jsonb(schema)))
    total = 0
    tables = [row[1] for row in schema if row[0] == "table"]
    for table in tables:
        query = "SELECT * FROM " + ident(table)
        cursor = source.execute(query)
        columns = [item[0] for item in cursor.description]
        target.execute("INSERT INTO legacy_tables VALUES (%s,%s,%s,0,'')",
                       (sid,table,Jsonb(columns)))
        digest = hashlib.sha256()
        count = 0
        with target.cursor() as cur:
            with cur.copy("COPY legacy_rows(source_id,table_name,ordinal,payload) FROM STDIN") as writer:
                for row in cursor:
                    payload = encode_row(row)
                    add_digest(digest,payload)
                    writer.write_row((sid,table,count,payload))
                    count += 1
        actual = hashlib.sha256()
        actual_count = 0
        with target.cursor(name="archive_verify") as cur:
            cur.execute("SELECT ordinal,payload FROM legacy_rows WHERE source_id=%s AND table_name=%s ORDER BY ordinal",(sid,table))
            for ordinal,payload in cur:
                if ordinal != actual_count:
                    raise RuntimeError("Archive ordinal mismatch")
                add_digest(actual,bytes(payload))
                actual_count += 1
        if count != actual_count or digest.digest() != actual.digest():
            raise RuntimeError("Legacy archive reconciliation failed")
        target.execute("UPDATE legacy_tables SET row_count=%s,digest=%s WHERE source_id=%s AND name=%s",
                       (count,digest.hexdigest(),sid,table))
        total += count
    return len(tables),total


def bundle_entries(root):
    root = offline_root(root)
    verify(root)
    entries = json.loads((root/"manifest.json").read_text(encoding="utf-8"))["entries"]
    return root,entries


class SmartListsConflict(ValueError):
    """Both sources exist and differ; an explicit per-list reconciliation is required."""


def smart_signature(root, name):
    path = (root/"data"/name).resolve(strict=True)
    if root/"data" not in path.parents:
        raise ValueError("Invalid Smart Lists member")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as source:
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        return tuple(fingerprint(source.execute("SELECT "+columns+" FROM "+old))
                     for old,_,columns,_,_ in SMART)


def choose_smart(roots, backend_name, dashboard_name):
    candidates = [(owner,name) for owner,name in (("backend",backend_name),("dashboard",dashboard_name))
                  if roots[owner][1].get(name,{}).get("kind")=="sqlite"]
    if not candidates:
        raise ValueError("No Smart Lists source in either bundle")
    if len(candidates)==2:
        a,b=candidates
        if smart_signature(roots[a[0]][0],a[1]) != smart_signature(roots[b[0]][0],b[1]):
            raise SmartListsConflict("Reconcile both Smart Lists stores before migration")
    return candidates[0]


def migrate_all(backend, dashboard, dsn, schema, *, main_db="kurtex.sqlite3",
                smart_db="kurtex-smart-lists.sqlite3", backend_smart_db="kurtex-smart-lists.sqlite3"):
    roots = {"backend":bundle_entries(backend),"dashboard":bundle_entries(dashboard)}
    if roots["backend"][0] == roots["dashboard"][0]:
        raise ValueError("Separate backend and dashboard bundles required")
    if roots["backend"][1].get(main_db,{}).get("kind") != "sqlite":
        raise ValueError("Missing main backend database member")
    selected_smart = choose_smart(roots,backend_smart_db,smart_db)
    typed = {}
    counts = {"sqlite_databases":0,"legacy_tables":0,"legacy_rows":0,"json_files":0,"other_files":0}
    cases = 0
    children = {}
    used = set()
    with CaseRepository(dsn,schema) as repo, repo.transaction() as target:
        repo.initialize(target)
        for ddl in (*DDL,*ARCHIVE_DDL):
            target.execute(ddl)
        for owner,(root,entries) in roots.items():
            for name,metadata in sorted(entries.items()):
                category = metadata["kind"]
                target.execute("INSERT INTO legacy_files VALUES (%s,%s,%s,%s,%s)",
                               (owner,name,category,metadata["sha256"],metadata["bytes"]))
                if category != "sqlite":
                    counts["json_files" if category == "json" else "other_files"] += 1
                    continue
                path = (root/"data"/name).resolve(strict=True)
                if root/"data" not in path.parents:
                    raise ValueError("Invalid database member")
                with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as source:
                    source.execute("PRAGMA query_only=ON")
                    source.execute("BEGIN")
                    tables,rows = archive(source,target,owner,name,metadata)
                    counts["sqlite_databases"] += 1
                    counts["legacy_tables"] += tables
                    counts["legacy_rows"] += rows
                    mapping = None
                    if owner == "backend" and name == main_db:
                        cases,children = load_case_rows(source,target,repo)
                        mapping = MAIN
                    elif (owner,name) == selected_smart:
                        mapping = SMART
                    elif owner == "backend" and Path(name).name == "web_account_codes.sqlite3":
                        mapping = CODES
                    elif owner == "backend" and Path(name).name == "web_remember_grants.sqlite3":
                        mapping = GRANTS
                    if mapping is not None:
                        destinations = {item[1] for item in mapping}
                        if used & destinations:
                            raise ValueError("Multiple sources for one typed domain")
                        typed.update(import_domain(source,target,mapping))
                        used.update(destinations)
        for root,_ in roots.values():
            verify(root)
        target.execute("INSERT INTO schema_migrations(version) VALUES (2)")
    return {"verified":True,"schema":schema,"cases":cases,"children":children,
            "typed_counts":typed,**counts,
            "scope":"Offline candidate; unmapped stores archived only, file bytes remain in backup, no runtime switch"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend_bundle")
    parser.add_argument("dashboard_bundle")
    parser.add_argument("--schema",required=True)
    parser.add_argument("--main-db",default="kurtex.sqlite3")
    parser.add_argument("--smart-db",default="kurtex-smart-lists.sqlite3")
    parser.add_argument("--backend-smart-db",default="kurtex-smart-lists.sqlite3")
    args = parser.parse_args()
    dsn = os.getenv("KURTEX_REHEARSAL_DATABASE_URL")
    if not dsn:
        parser.error("KURTEX_REHEARSAL_DATABASE_URL required")
    try:
        print(json.dumps(migrate_all(args.backend_bundle,args.dashboard_bundle,dsn,args.schema,
                    main_db=args.main_db,smart_db=args.smart_db,backend_smart_db=args.backend_smart_db),indent=2))
    except Exception as exc:
        print(json.dumps({"verified":False,"error_type":type(exc).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
