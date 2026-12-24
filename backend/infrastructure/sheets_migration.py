"""Verified Smart Lists and Fleet Sheets shadow migration.

Explicit source schemas; preserve row order, raw JSON, audit/deleted records,
revisions and attachment bytes. Presence is ephemeral. Target is isolated.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from psycopg import sql
from backend.storage.migration_inventory import checksum, identifier, inventory

TEXT, INT, BLOB = "text", "bigint", "bytea"

def columns(names, ints="", blobs=""):
    return tuple((name, INT if name in ints.split() else BLOB if name in blobs.split() else TEXT)
                 for name in names.split())

SMART = {
    "lists": (columns("id name fields archived created_by","archived"),("id",)),
    "entries": (columns("id list_id values_json updated_by updated_at"),("id",)),
    "entry_audit": (columns("id entry_id list_id actor action values_json created_at","id"),("id",)),
    "list_appearance": (columns("list_id color"),("list_id",)),
}
FLEET = {
    "fleet_sheet_workspace_access": (columns("user_id granted_by granted_at"), ("user_id",)),
    "fleet_sheet_workspace_access_audit": (columns("id user_id actor_id action created_at","id"), ("id",)),
    "fleet_sheet_folders": (columns("id name created_by access_json created_at modified_at revision description owner_id","revision"),("id",)),
    "fleet_sheet_ownership_audit": (columns("id resource_type resource_id previous_owner new_owner actor created_at","id"),("id",)),
    "fleet_sheets": (columns("id name columns_json revision created_by archived folder_id owner_id","revision archived"),("id",)),
    "fleet_sheet_rows": (columns("id sheet_id position values_json revision","position revision"),("id",)),
    "fleet_sheet_audit": (columns("id sheet_id actor action created_at actor_name","id"),("id",)),
    "fleet_sheet_settings": (columns("sheet_id data_json"),("sheet_id",)),
    "fleet_sheet_comments": (columns("id sheet_id row_id actor message created_at actor_name"),("id",)),
    "fleet_sheet_files": (columns("id sheet_id row_id actor name size data created_at kind actor_name","size","data"),("id",)),
    "fleet_sheet_sheet_files": (columns("id sheet_id actor actor_name name size data kind created_at","size","data"),("id",)),
    "fleet_sheet_summary_fields": (columns("sheet_id fields_json"),("sheet_id",)),
    "fleet_sheet_notes": (columns("id sheet_id actor message created_at actor_name"),("id",)),
    "fleet_sheet_cell_styles": (columns("row_id column_id style_json"),("row_id","column_id")),
    "fleet_sheet_import_receipts": (columns("actor token result_json"),("actor","token")),
    "fleet_sheet_deleted_rows": (columns("id sheet_id snapshot_json deleted_at"),("id",)),
}
OPTIONAL = {"fleet_sheet_workspace_access","fleet_sheet_workspace_access_audit","fleet_sheet_folders","fleet_sheet_ownership_audit","fleet_sheet_import_receipts","fleet_sheet_deleted_rows"}
EPHEMERAL = {"fleet_sheet_presence"}

def fingerprint(row):
    encoded = [{"blob_sha256":hashlib.sha256(x).hexdigest(),"bytes":len(x)}
               if isinstance(x,(bytes,memoryview)) else x for x in row]
    return (json.dumps(encoded,ensure_ascii=True,allow_nan=False,separators=(",",":"))+"\n").encode()

def order_sql(fields, keys):
    kinds=dict(fields)
    return sql.SQL(",").join(sql.SQL('{} COLLATE "C"').format(sql.Identifier(k))
                             if kinds[k]==TEXT else sql.Identifier(k) for k in keys)

def validated_table(table, fields, keys):
    if table["kind"]!="table" or {c["name"] for c in table["columns"]}!={c for c,_ in fields}:
        raise ValueError("Unexpected sheets columns: "+table["name"])
    pk=tuple(c["name"] for c in sorted((c for c in table["columns"] if c["pk"]),key=lambda c:c["pk"]))
    if pk!=keys:
        raise ValueError("Unexpected sheets primary key: "+table["name"])

def copy_and_verify(pg, directory, manifest, schema):
    if not re.fullmatch(r"kurtex_sheets_[a-f0-9]{32}",schema):
        raise ValueError("Isolated sheets schema required")
    if manifest is None:
        raise ValueError("Verified manifest required")
    root=Path(directory)
    dbs={d["name"]:d for d in inventory(root,manifest)["databases"]}
    sources={"kurtex-smart-lists.sqlite3":SMART,"kurtex.sqlite3":FLEET}
    for name,mapping in sources.items():
        if name not in dbs:
            raise ValueError("Required sheets backup missing: "+name)
        db=dbs[name]
        actual={t["name"]:t for t in db["tables"]}
        relevant=set(actual) if mapping is SMART else {t for t in actual if t.startswith("fleet_sheet")}
        unknown=relevant-set(mapping)-(EPHEMERAL if mapping is FLEET else set())
        if unknown: raise ValueError("Unmapped sheets tables: "+",".join(sorted(unknown)))
        for table,(fields,keys) in mapping.items():
            if table not in actual and table in OPTIONAL:
                continue
            if table not in actual: raise ValueError("Missing sheets table: "+table)
            if table=="fleet_sheets":
                present={c["name"] for c in actual[table]["columns"]}
                fields=tuple(pair for pair in fields if pair[0] in present or pair[0] not in ("folder_id","owner_id"))
            validated_table(actual[table],fields,keys)
    result={}
    with pg.transaction() as target:
        target.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        for name,mapping in sources.items():
            actual={t["name"] for t in dbs[name]["tables"]}
            source_path=root/name
            with closing(sqlite3.connect(source_path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
                source.execute("PRAGMA query_only=ON")
                for table,(fields,keys) in mapping.items():
                    # SQLite Smart Lists sorts by rowid. Preserve its order explicitly.
                    extra=(("source_order",INT),) if table=="lists" else ()
                    target_fields=fields+extra
                    ident=sql.Identifier(schema,table)
                    declarations=[sql.SQL("{} {}").format(sql.Identifier(col),sql.SQL(kind)) for col,kind in target_fields]
                    declarations.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(map(sql.Identifier,keys))))
                    target.execute(sql.SQL("CREATE TABLE {} ({})").format(ident,sql.SQL(",").join(declarations)))
                    names=sql.SQL(",").join(sql.Identifier(col) for col,_ in target_fields)
                    insert=sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(ident,names,sql.SQL(",").join(sql.Placeholder() for _ in target_fields))
                    expected=hashlib.sha256(); count=0
                    if table in actual:
                        available={r[1] for r in source.execute("PRAGMA table_info("+identifier(table)+")")}
                        select="SELECT "+",".join(identifier(col) if col in available else "NULL" for col,_ in fields)+(",rowid" if extra else "")+" FROM "+identifier(table)+" ORDER BY "+",".join(identifier(k)+" COLLATE BINARY" for k in keys)
                        rows=source.execute(select)
                        batch_size=1 if any(kind==BLOB for _,kind in fields) else 250
                        with target.cursor() as cur:
                            while batch:=rows.fetchmany(batch_size):
                                for row in batch:
                                    expected.update(fingerprint(row)); count+=1
                                cur.executemany(insert,batch)
                    # A server-side cursor bounds memory for attachment blobs.
                    observed=hashlib.sha256(); seen=0
                    query=sql.SQL("SELECT {} FROM {} ORDER BY {}").format(names,ident,order_sql(fields,keys))
                    with target.cursor(name="verify_"+table) as cur:
                        cur.itersize=1 if any(kind==BLOB for _,kind in fields) else 250
                        cur.execute(query)
                        for row in cur:
                            observed.update(fingerprint(tuple(row[col] for col,_ in target_fields))); seen+=1
                    if count!=seen or expected.digest()!=observed.digest():
                        raise ValueError("Sheets reconciliation failed: "+table)
                    result[table]={"count":count,"sha256":expected.hexdigest()}
            if mapping is SMART:
                # Continue above both retained audit IDs and SQLite's historical
                # AUTOINCREMENT watermark; never reuse a deleted audit ID.
                with closing(sqlite3.connect(source_path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
                    seq=source.execute("SELECT seq FROM sqlite_sequence WHERE name='entry_audit'").fetchone()
                    watermark=int(seq[0]) if seq else 0
                for table,col,sequence,minimum in (
                    ("entry_audit","id","smart_list_audit_seq",watermark),
                    ("lists","source_order","smart_list_order_seq",0),
                ):
                    row=target.execute(sql.SQL("SELECT coalesce(max({}),0) AS maximum FROM {}")
                                       .format(sql.Identifier(col),sql.Identifier(schema,table))).fetchone()
                    start=max(int(row["maximum"]),minimum,0)+1
                    target.execute(sql.SQL("CREATE SEQUENCE {} AS bigint START WITH {}")
                                   .format(sql.Identifier(schema,sequence),sql.Literal(start)))
                target.execute(sql.SQL("CREATE INDEX ON {} (list_id,updated_at DESC,id DESC)")
                               .format(sql.Identifier(schema,"entries")))
                target.execute(sql.SQL("CREATE UNIQUE INDEX ON {} (source_order)")
                               .format(sql.Identifier(schema,"lists")))
            if mapping is FLEET:
                # Runtime defaults are installed only after exact source row
                # reconciliation; no existing business data is rewritten.
                for table,column,value in (
                    ("fleet_sheet_folders","revision",sql.Literal(1)),
                    ("fleet_sheet_folders","description",sql.Literal("")),
                    ("fleet_sheet_folders","modified_at",sql.SQL("to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')")),
                    ("fleet_sheets","revision",sql.Literal(1)),
                    ("fleet_sheets","archived",sql.Literal(0)),
                    ("fleet_sheet_rows","revision",sql.Literal(1)),
                    *((table,"created_at",sql.SQL("to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')"))
                      for table in ("fleet_sheet_workspace_access_audit","fleet_sheet_folders","fleet_sheet_ownership_audit","fleet_sheet_audit","fleet_sheet_comments","fleet_sheet_files","fleet_sheet_sheet_files","fleet_sheet_notes")),
                    ("fleet_sheet_deleted_rows","deleted_at",sql.SQL("to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')")),
                ):
                    target.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} SET DEFAULT {}").format(
                        sql.Identifier(schema,table),sql.Identifier(column),value))
                for audit_name in ("fleet_sheet_workspace_access_audit","fleet_sheet_audit","fleet_sheet_ownership_audit"):
                    audit_table=sql.Identifier(schema,audit_name)
                    maximum=target.execute(sql.SQL("SELECT coalesce(max(id),0) AS n FROM {}").format(audit_table)).fetchone()["n"]
                    sequence=sql.Identifier(schema,audit_name+"_seq")
                    target.execute(sql.SQL("CREATE SEQUENCE {} AS bigint START WITH {}").format(sequence,sql.Literal(max(0,int(maximum))+1)))
                    target.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id SET DEFAULT nextval({}::regclass)").format(audit_table,sql.Literal(sequence.as_string(target))))
                    target.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.id").format(sequence,audit_table))
                for table,cols in (
                    ("fleet_sheet_rows",("sheet_id","position","id")),
                    ("fleet_sheet_audit",("sheet_id","id")),
                    ("fleet_sheet_comments",("sheet_id","row_id","created_at")),
                    ("fleet_sheet_files",("sheet_id","row_id")),
                    ("fleet_sheet_sheet_files",("sheet_id","created_at")),
                    ("fleet_sheet_notes",("sheet_id","created_at")),
                ):
                    target.execute(sql.SQL("CREATE INDEX ON {} ({})").format(sql.Identifier(schema,table),sql.SQL(",").join(map(sql.Identifier,cols))))
            if checksum(source_path)!=dbs[name]["sha256"]:
                raise ValueError("Source sheets snapshot changed")
    return {"tables":result,"exact_rows_verified":True,"attachment_bytes_verified":True,
            "smart_list_order_preserved":True,"presence_excluded":True}
