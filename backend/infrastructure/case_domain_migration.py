"""Explicit mainline case-domain mapping for an isolated PostgreSQL rehearsal.

This is not a production migration or a replacement for the existing SQLite store.
All selected SQLite columns are preserved verbatim, including raw JSON and legacy
monetary strings. Unknown/missing columns fail closed rather than being discarded.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from backend.storage.migration_inventory import inventory, checksum
from backend.ai.fleet_expenses import case_total_cents

# Columns taken from the current mainline schema, not from an older branch.
TEXT="text"
INT="bigint"
REAL="double precision"
TABLES={
    "cases": (
        ("id",TEXT),("status",TEXT),("agent_id",INT),("opened_at",TEXT),
        ("assigned_at",TEXT),("reported_at",TEXT),("closed_at",TEXT),("updated_at",TEXT),
        ("report_msg_id",INT),("unit_number",TEXT),("driver_name",TEXT),("group_name",TEXT),
        ("source",TEXT),("workspace_request_id",TEXT),("created_by_id",TEXT),("data_json",TEXT),
        ("board_stage",TEXT),("board_rank",REAL),("priority",TEXT),("vehicle_type",TEXT),
        ("issue_text",TEXT),("shop_info",TEXT),("amount",TEXT),("load_type",TEXT),("pickup",TEXT),
        ("delivery",TEXT),("notes_count",INT),("attachment_count",INT)),
    "case_notes": (
        ("id",TEXT),("case_id",TEXT),("author_id",TEXT),("author_name",TEXT),("body",TEXT),
        ("reply_to_id",TEXT),("file_ids_json",TEXT),("mentions_json",TEXT),("pinned",INT),
        ("created_at",TEXT),("edited_at",TEXT),("deleted_at",TEXT)),
    "case_attachments": (
        ("id",TEXT),("case_id",TEXT),("name",TEXT),("size",INT),("extension",TEXT),
        ("category",TEXT),("proof_type",TEXT),("description",TEXT),("version_num",INT),
        ("versions_json",TEXT),("uploaded_by",TEXT),("uploaded_by_id",TEXT),("created_at",TEXT)),
    "case_events": (
        ("id",INT),("case_id",TEXT),("event_type",TEXT),("actor_id",TEXT),("actor_name",TEXT),
        ("summary_json",TEXT),("created_at",TEXT)),
    "financial_audit": (
        ("id",INT),("case_id",TEXT),("event",TEXT),("before_json",TEXT),("after_json",TEXT),
        ("created_at",TEXT),("actor_id",TEXT),("source",TEXT)),
    "case_recycle_bin": (
        ("id",INT),("case_id",TEXT),("snapshot_json",TEXT),("sha256",TEXT),("deleted_at",TEXT),
        ("actor_id",TEXT),("actor_name",TEXT)),
}

def canonical(row):
    return json.dumps(list(row),ensure_ascii=True,allow_nan=False,separators=(",",":")).encode("utf-8")

def summarize(rows):
    h=hashlib.sha256()
    for row in rows:
        h.update(canonical(row)+b"\n")
    return {"count":len(rows),"sha256":h.hexdigest()}

def source_rows(directory,manifest):
    """Read a verified, standalone backup. Never write to source or export row values to logs."""
    if manifest is None:
        raise ValueError("Verified manifest is required")
    root=Path(directory)
    inspected=inventory(root,manifest)
    core=next(x for x in inspected["databases"] if x["name"]=="kurtex.sqlite3")
    tables={t["name"]:t for t in core["tables"]}
    result={}
    with closing(sqlite3.connect((root/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        for name,fields in TABLES.items():
            if name not in tables:
                # Recycle bin is created lazily by the first deletion.
                if name=="case_recycle_bin":
                    result[name]=[];continue
                raise ValueError("Required case-domain table missing: "+name)
            columns=[c for c,_ in fields]
            actual={c["name"] for c in tables[name]["columns"]}
            if actual!=set(columns):
                raise ValueError("Case-domain schema mismatch: "+name)
            # Names are constants, never supplied by a user or a database.
            result[name]=list(conn.execute("SELECT "+",".join('"'+c+'"' for c in columns)+' FROM "'+name+'" ORDER BY id COLLATE BINARY'))
        for row in result["case_recycle_bin"]:
            if hashlib.sha256(row[2].encode("utf-8")).hexdigest()!=row[3]:
                raise ValueError("Recycle record checksum mismatch")
            if str(json.loads(row[2]).get("id"))!=str(row[1]):
                raise ValueError("Recycle record identity mismatch")
    if checksum(root/"kurtex.sqlite3")!=core["sha256"]:
        raise ValueError("Source snapshot changed during reconciliation")
    return result

def cents(rows):
    fields=[c for c,_ in TABLES["cases"]]
    index=fields.index("data_json")
    total=0
    for row in rows:
        case=json.loads(row[index])
        if not isinstance(case,dict) or str(case.get("id"))!=str(row[0]):
            raise ValueError("Canonical case identity mismatch")
        total+=case_total_cents(case)
    return total

def copy_and_verify(pg,source,schema_name):
    from psycopg import sql
    import re
    if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema_name):
        raise ValueError("Rehearsal schema name required")
    schema=sql.Identifier(schema_name)
    def table(name):return sql.Identifier(schema_name,name)
    if set(source)!=set(TABLES):
        raise ValueError("Incomplete case-domain source")
    expected={name:summarize(rows) for name,rows in source.items()}
    expected_cents=cents(source["cases"])
    # All changes are contained in a newly created schema; no existing tables are overwritten.
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        for name,fields in TABLES.items():
            declarations=[sql.SQL("{} {}{}").format(sql.Identifier(c),sql.SQL(t),sql.SQL(" PRIMARY KEY" if c=="id" else "")) for c,t in fields]
            conn.execute(sql.SQL("CREATE TABLE {} ({})").format(table(name),sql.SQL(",").join(declarations)))
            names=sql.SQL(",").join(map(sql.Identifier,[c for c,_ in fields]))
            values=sql.SQL(",").join(sql.Placeholder() for _ in fields)
            command=sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(table(name),names,values)
            with conn.cursor() as cursor:
                for start in range(0,len(source[name]),500):
                    cursor.executemany(command,source[name][start:start+500])
        # Verify inside the import transaction, so any mismatch rolls back all tables.
        actual={}
        for name,fields in TABLES.items():
            names=sql.SQL(",").join(map(sql.Identifier,[c for c,_ in fields]))
            order=sql.SQL('id COLLATE "C"') if fields[0][1]==TEXT else sql.SQL("id")
            rows=conn.execute(sql.SQL("SELECT {} FROM {} ORDER BY {}").format(names,table(name),order)).fetchall()
            actual[name]=[tuple(row[c] for c,_ in fields) for row in rows]
            if summarize(actual[name])!=expected[name]:
                raise ValueError("Exact row reconciliation failed: "+name)
        if cents(actual["cases"])!=expected_cents:
            raise ValueError("Financial reconciliation failed")
    return {"tables":{k:v["count"] for k,v in expected.items()},
            "financial_cents":expected_cents,"exact_rows_verified":True}
