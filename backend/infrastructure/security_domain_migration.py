"""Exact, isolated import of web security state, without printing credentials."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3

from psycopg import sql
from backend.infrastructure.core_domain_migration import fields
from backend.infrastructure.case_domain_migration import summarize, TEXT
from backend.storage.migration_inventory import inventory, identifier, checksum

SOURCE = "web_security.sqlite3"
TABLES = {
    "session_parents": (fields("child_id parent_id"), ("child_id",)),
    "sessions": (fields("id uid client created seen expires revoked", "uid created seen expires revoked"), ("id",)),
    "limits": (fields("key window count", "window count"), ("key",)),
    "settings": (fields("key value", "value"), ("key",)),
    "totp": (fields("uid nonce enabled last_step created", "uid enabled last_step created"), ("uid",)),
}


def migrate(pg, directory, manifest, schema):
    if not re.fullmatch(r"kurtex_security_[a-f0-9]{32}", schema):
        raise ValueError("Isolated security rehearsal schema required")
    if manifest is None:
        raise ValueError("Verified snapshot manifest required")
    root = Path(directory)
    report = next((d for d in inventory(root, manifest)["databases"] if d["name"] == SOURCE), None)
    if report is None:
        raise ValueError("Security database missing from verified snapshot")
    actual = {t["name"]: t for t in report["tables"]}
    if set(actual) not in (set(TABLES), set(TABLES) - {"session_parents"}):
        raise ValueError("Unmapped web security table")
    counts = {}
    path = root / SOURCE
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)) as source:
        source.execute("PRAGMA query_only=ON")
        with pg.transaction() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            for name, (cols, keys) in TABLES.items():
                if name=="session_parents" and name not in actual:
                    conn.execute(sql.SQL("CREATE TABLE {} (child_id text PRIMARY KEY, parent_id text NOT NULL)")
                                 .format(sql.Identifier(schema,name)))
                    counts[name]=0
                    continue
                table = actual[name]
                pk = tuple(c["name"] for c in sorted((c for c in table["columns"] if c["pk"]), key=lambda c: c["pk"]))
                if table["kind"] != "table" or pk != keys or {c["name"] for c in table["columns"]} != {c for c, _ in cols}:
                    raise ValueError("Unexpected security schema: " + name)
                rows = list(source.execute("SELECT " + ",".join(identifier(c) for c, _ in cols) +
                                           " FROM " + identifier(name) + " ORDER BY " +
                                           ",".join(identifier(k)+" COLLATE BINARY" for k in keys)))
                target = sql.Identifier(schema, name)
                names = sql.SQL(",").join(sql.Identifier(c) for c, _ in cols)
                declarations = [sql.SQL("{} {} NOT NULL").format(sql.Identifier(c), sql.SQL(t)) for c, t in cols]
                declarations.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(map(sql.Identifier, keys))))
                conn.execute(sql.SQL("CREATE TABLE {} ({})").format(target, sql.SQL(",").join(declarations)))
                insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(target, names,
                            sql.SQL(",").join(sql.Placeholder() for _ in cols))
                with conn.cursor() as cur:
                    for offset in range(0, len(rows), 500):
                        cur.executemany(insert, rows[offset:offset+500])
                order = sql.SQL(",").join(sql.SQL('{} COLLATE "C"').format(sql.Identifier(k))
                            if dict(cols)[k] == TEXT else sql.Identifier(k) for k in keys)
                observed = conn.execute(sql.SQL("SELECT {} FROM {} ORDER BY {}").format(names, target, order)).fetchall()
                if summarize(rows) != summarize([tuple(r[c] for c, _ in cols) for r in observed]):
                    raise ValueError("Security record reconciliation failed: " + name)
                counts[name] = len(rows)
            conn.execute(sql.SQL("CREATE INDEX ON {} (uid,expires)").format(sql.Identifier(schema, "sessions")))
            if checksum(path) != report["sha256"]:
                raise ValueError("Security snapshot changed")
    return {"tables": counts, "exact_rows_verified": True, "auth_runtime_verified": False}
