"""Exact AI database shadow migration; validate media references separately.

No production runtime switch. Require verified standalone SQLite snapshots and a
separate read-only copy of referenced AI media. Media bytes are not inserted into
PostgreSQL; the next cutover gate must verify their destination in object storage.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from psycopg import sql
from backend.storage.migration_inventory import inventory, checksum, identifier

TEXT, INT, REAL = "text", "bigint", "double precision"


def fields(names, ints="", reals=""):
    return tuple((n, INT if n in ints.split() else REAL if n in reals.split() else TEXT) for n in names.split())


SOURCES = {
    "ai_chats.sqlite3": {
        "users": (fields("id chats"), ("id",), "chat_users"),
        "metadata": (fields("id"), ("id",), "chat_metadata"),
    },
    "ai_learning.sqlite3": {
        "lessons": (fields("id source_key source_type title evidence fingerprint status content tags reviewer created_at updated_at"), ("id",), "lessons"),
    },
    "fleet_knowledge.sqlite3": {
        "fleet_cases": (fields("case_id fingerprint status searchable payload quality updated_at"), ("case_id",), "fleet_cases"),
        "deleted_case_ids": (fields("case_id"), ("case_id",), "deleted_case_ids"),
    },
    "ai_knowledge_index.sqlite3": {
        "documents": (fields("id signature title source"), ("id",), "documents"),
        "chunks": (fields("doc ordinal offset content terms vector model", "ordinal offset"), ("doc", "ordinal"), "chunks"),
        "usage": (fields("doc retrievals last_retrieved", "retrievals", "last_retrieved"), ("doc",), "usage"),
    },
}


def digest_row(row):
    return (json.dumps(list(row), ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def references(raw):
    chats = json.loads(raw)
    if not isinstance(chats, list):
        raise ValueError("Invalid chat snapshot")
    for chat in chats:
        if not isinstance(chat, dict):
            raise ValueError("Invalid chat record")
        for attachment in chat.get("attachments") or []:
            if not isinstance(attachment, dict):
                raise ValueError("Invalid chat attachment")
            for item in [attachment, *(attachment.get("frames") or [])]:
                if not isinstance(item, dict):
                    raise ValueError("Invalid chat media frame")
                for key in ("blob", "audio_blob"):
                    value = item.get(key)
                    if value:
                        if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
                            raise ValueError("Invalid chat media reference")
                        yield value


def check_media(root, refs):
    if root.is_symlink():
        raise ValueError("Symlink media directory forbidden")
    for digest in refs:
        path = root / digest
        if path.is_symlink() or not path.is_file():
            raise ValueError("Referenced AI media missing")
        if checksum(path) != digest:
            raise ValueError("Referenced AI media checksum mismatch")


def migrate(pg, directory, manifest, media_dir, schema):
    if not re.fullmatch(r"kurtex_ai_[a-f0-9]{32}", schema):
        raise ValueError("Isolated AI rehearsal schema required")
    if manifest is None:
        raise ValueError("Verified manifest required")
    root = Path(directory)
    dbs = {d["name"]: d for d in inventory(root, manifest)["databases"]}
    for name, mapping in SOURCES.items():
        if name not in dbs:
            raise ValueError("Missing AI snapshot: " + name)
        actual = {t["name"]: t for t in dbs[name]["tables"]}
        if set(actual) != set(mapping):
            raise ValueError("Unexpected AI schema: " + name)
        for table, (cols, keys, _) in mapping.items():
            t = actual[table]
            if t["kind"] != "table" or {c["name"] for c in t["columns"]} != {c for c,_ in cols}:
                raise ValueError("Unexpected AI table columns: " + table)
            pk = tuple(c["name"] for c in sorted((c for c in t["columns"] if c["pk"]), key=lambda c:c["pk"]))
            if pk != keys:
                raise ValueError("Unexpected AI primary key: " + table)
    refs = set()
    report = {}
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        for name, mapping in SOURCES.items():
            path = root / name
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)) as source:
                source.execute("PRAGMA query_only=ON")
                for table,(cols,keys,dest) in mapping.items():
                    target = sql.Identifier(schema,dest)
                    declarations = [sql.SQL("{} {}").format(sql.Identifier(c),sql.SQL(t)) for c,t in cols]
                    declarations.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(map(sql.Identifier,keys))))
                    if dest == "lessons":
                        declarations.append(sql.SQL("UNIQUE (source_key)"))
                    conn.execute(sql.SQL("CREATE TABLE {} ({})").format(target,sql.SQL(",").join(declarations)))
                    select = "SELECT "+",".join(identifier(c) for c,_ in cols)+" FROM "+identifier(table)+" ORDER BY "+",".join(identifier(k)+" COLLATE BINARY" for k in keys)
                    names = sql.SQL(",").join(sql.Identifier(c) for c,_ in cols)
                    insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(target,names,sql.SQL(",").join(sql.Placeholder() for _ in cols))
                    expected, observed = hashlib.sha256(), hashlib.sha256()
                    count, seen = 0, 0
                    cursor = source.execute(select)
                    batch_size = 1 if dest == "chat_users" else 200
                    with conn.cursor() as cur:
                        while batch := cursor.fetchmany(batch_size):
                            for row in batch:
                                expected.update(digest_row(row));count+=1
                                if dest=="chat_users":
                                    refs.update(references(row[1]))
                            cur.executemany(insert,batch)
                    kinds = dict(cols)
                    order = sql.SQL(",").join(sql.SQL('{} COLLATE "C"').format(sql.Identifier(k)) if kinds[k]==TEXT else sql.Identifier(k) for k in keys)
                    with conn.cursor(name="verify_"+dest) as cur:
                        cur.itersize=batch_size
                        cur.execute(sql.SQL("SELECT {} FROM {} ORDER BY {}").format(names,target,order))
                        for row in cur:
                            observed.update(digest_row(tuple(row[c] for c,_ in cols)));seen+=1
                    if seen!=count or observed.digest()!=expected.digest():
                        raise ValueError("AI reconciliation failed: "+dest)
                    report[dest]={"count":count,"sha256":expected.hexdigest()}
            if checksum(path)!=dbs[name]["sha256"]:
                raise ValueError("AI source snapshot changed")
        check_media(Path(media_dir), refs)
    return {"tables":report,"exact_rows_verified":True,"referenced_media_verified":len(refs),"media_destination_verified":False}
