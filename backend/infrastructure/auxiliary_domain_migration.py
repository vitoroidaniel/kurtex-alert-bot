"""Explicit migration of auxiliary domains discovered in the real backup.

Columns and table coverage are fixed to the observed production inventory.
Use only known SQLite scalar types and primary keys from verified schema
metadata; preserve exact stored values, not a SQL compatibility layer.
"""
from contextlib import closing
import hashlib
import re
import sqlite3
from pathlib import Path

from psycopg import sql
from backend.storage.migration_inventory import inventory, identifier, checksum
from backend.infrastructure.real_archive_rehearsal import encoded_row

PARTS = {
    "parts_import_jobs": "id actor_id actor_name source_name token status items results skipped stop started updated lease lease_until current",
    "parts_manual_import_lock": "id lock_token actor_id actor_name source_name total processed imported started_at updated_at",
    "parts_manual_items": "id part_number part_number_norm name manufacturer category location oem_numbers_json compatibility summary how_it_works symptoms_json checks_json recommended_action specs_json photos_json sources_json keywords created_by created_by_name created_at updated_at equipment_type related_context estimated_price price_quotes_json",
    "parts_manual_photos": "id part_id position data url digest actor_id created_at",
    "parts_visual_assets": "digest size source_url created_at",
    "parts_visual_gallery": "identity photos_json checked_at expires_at",
}
# Later snapshots include supplier configuration, job evidence and recovery archives.
OPTIONAL_PARTS = {
    "parts_verified_identity":"part_number_norm name category confirmed_by confirmed_at",
    "parts_identity_archive":"id part_id original_json reason archived_at",
    "parts_identity_migrations":"name applied_at",
    "parts_suppliers":"domain enabled priority browser_enabled adapter",
    "parts_supplier_migrations":"id",
    "parts_supplier_audit":"id domain actor previous_enabled previous_priority enabled priority created",
    "parts_search_cache":"key payload expires",
    "parts_confirmed_details":"identity fields actor updated",
    "parts_image_fingerprints":"identity image_url digest",
    "parts_correction_log":"id part_id actor changes created",
    "parts_benchmark_runs":"run_id status results updated",
    "parts_optional_usage":"provider day requests",
    "parts_engine_events":"id kind status duration_ms count created",
    "parts_price_history":"identity source day observed_at price payload",
    "parts_cross_reference_evidence":"identity code source_url payload",
    "parts_image_feedback":"identity image_url decision actor created",
    "parts_maintenance_state":"part_id next_check lease_until lease status checked_at",
    "parts_maintenance_daily":"day jobs",
    "parts_enrichment_jobs":"id actor fingerprint payload status stage progress result error lease lease_until attempts created updated",
    "parts_visual_verdicts":"cache_key verdict checked_at",
    "parts_provider_usage":"day requests",
    "parts_deleted_photo_archive":"id part_id position data url digest actor_id created_at archived_at",
    "parts_deleted_gallery_archive":"identity photos_json checked_at expires_at archived_at",
}
ARCHIVES = {"parts_deleted_photo_archive", "parts_deleted_gallery_archive"}
SOURCES = {
    "attachment_bucket_migration.sqlite3": {"verified": "object_key size mtime_ns sha256"},
    "mobile_auth.sqlite3": {"mobile_codes": "jti expires", "mobile_tokens": "hash user_id expires"},
    "web_account_codes.sqlite3": {"web_code_messages": "chat_id message_id expires", "web_codes": "digest uid expires"},
    "web_remember_grants.sqlite3": {"grants": "digest uid expires"},
    "web_sso_codes.sqlite3": {"codes": "digest expires"},
}
TYPES = {"TEXT":"text","INTEGER":"bigint","INT":"bigint","REAL":"double precision","FLOAT":"double precision","BLOB":"bytea"}


def migrate(pg, directory, manifest, schema):
    if not re.fullmatch(r"kurtex_aux_[a-f0-9]{32}",schema):
        raise ValueError("Isolated auxiliary schema required")
    if manifest is None:
        raise ValueError("Verified manifest required")
    root=Path(directory)
    dbs={d["name"]:d for d in inventory(root,manifest)["databases"]}
    counts={}
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        for dbname,mapping in {**SOURCES,"kurtex.sqlite3":PARTS}.items():
            if dbname not in dbs:
                raise ValueError("Auxiliary database missing: "+dbname)
            report=dbs[dbname]
            actual={t["name"]:t for t in report["tables"]}
            if dbname!="kurtex.sqlite3" and set(actual)!=set(mapping):
                raise ValueError("Unexpected auxiliary tables: "+dbname)
            path=root/dbname
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
                source.execute("PRAGMA query_only=ON")
                if dbname=="kurtex.sqlite3":
                    mapping={**mapping, **{k:v for k,v in OPTIONAL_PARTS.items() if k in actual}}
                for name,expected_cols in mapping.items():
                    table=actual.get(name)
                    if not table or table["kind"]!="table":
                        raise ValueError("Missing auxiliary table: "+name)
                    cols=table["columns"]
                    if {c["name"] for c in cols}!=set(expected_cols.split()) or any(c["hidden"] for c in cols):
                        raise ValueError("Auxiliary column mismatch: "+name)
                    keys=[c["name"] for c in sorted((c for c in cols if c["pk"]),key=lambda c:c["pk"])]
                    # CREATE TABLE AS archives have no key. Retain duplicates and their source order.
                    archive=name in ARCHIVES
                    if archive:
                        if keys: raise ValueError("Unexpected archive key")
                        cols=[*cols,dict(name="rowid",type="INTEGER",notnull=True)]
                        keys=["rowid"]
                    if not keys:
                        raise ValueError("Auxiliary table without primary key: "+name)
                    kinds={c["name"]:("text" if archive and c["name"]=="archived_at" and not c["type"] else TYPES[c["type"].upper()]) for c in cols}
                    names=[c["name"] for c in cols]
                    dest=name if dbname=="kurtex.sqlite3" else dbname.removesuffix(".sqlite3")+"_"+name
                    ident=sql.Identifier(schema,dest)
                    decl=[sql.SQL("{} {}{}").format(sql.Identifier(c["name"]),sql.SQL(kinds[c["name"]]),
                          sql.SQL(" NOT NULL" if c["notnull"] else "")) for c in cols]
                    decl.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(map(sql.Identifier,keys))))
                    conn.execute(sql.SQL("CREATE TABLE {} ({})").format(ident,sql.SQL(",").join(decl)))
                    columns=sql.SQL(",").join(map(sql.Identifier,names))
                    insert=sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(ident,columns,sql.SQL(",").join(sql.Placeholder() for _ in names))
                    select="SELECT "+",".join(map(identifier,names))+" FROM "+identifier(name)+" ORDER BY "+",".join(identifier(k)+" COLLATE BINARY" for k in keys)
                    expected,observed=hashlib.sha256(),hashlib.sha256()
                    count=seen=0
                    cursor=source.execute(select)
                    batch_size=1 if "bytea" in kinds.values() else 250
                    with conn.cursor() as cur:
                        while batch:=cursor.fetchmany(batch_size):
                            for row in batch:
                                expected.update(encoded_row(row)+b"\n")
                                count+=1
                            cur.executemany(insert,batch)
                    order=sql.SQL(",").join(sql.SQL('{} COLLATE "C"').format(sql.Identifier(k))
                            if kinds[k]=="text" else sql.Identifier(k) for k in keys)
                    with conn.cursor(name="verify_"+dest) as cur:
                        cur.itersize=batch_size
                        cur.execute(sql.SQL("SELECT {} FROM {} ORDER BY {}").format(columns,ident,order))
                        for row in cur:
                            observed.update(encoded_row([row[c] for c in names])+b"\n")
                            seen+=1
                    if count!=seen or expected.digest()!=observed.digest():
                        raise ValueError("Auxiliary record reconciliation failed: "+name)
                    counts[dest]=count
            if checksum(path)!=report["sha256"]:
                raise ValueError("Auxiliary source snapshot changed")
        from backend.infrastructure.parts_recovery import prepare
        prepare(conn, schema)
        from backend.infrastructure.store_runtime_schema import prepare_parts
        prepare_parts(conn, schema)
    return {"tables":counts,"exact_rows_verified":True,"application_runtime_verified":False}
