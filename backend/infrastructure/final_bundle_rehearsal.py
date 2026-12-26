"""End-to-end synthetic frozen backend bundle import; no production credentials."""
import hashlib
import json
import os
import pickle
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from backend.infrastructure.case_domain_rehearsal import fixture
from backend.infrastructure.final_import_coordinator import run,REQUIRED_FILES
from backend.infrastructure import auxiliary_domain_migration as aux,security_domain_migration as security,ai_domain_migration as ai
from backend.infrastructure.media_copy_manifest import inventory as media_inventory
from backend.infrastructure.native_legacy_document_import import DOCUMENTS
from backend.storage.migration_inventory import checksum,identifier
from backup_start import snapshot

def table(conn,name,columns,keys):
    kinds={"bigint":"INTEGER","double precision":"REAL","bytea":"BLOB","text":"TEXT"}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone():return
    decl=[identifier(col)+" "+kinds[kind] for col,kind in columns]
    decl.append("PRIMARY KEY ("+",".join(map(identifier,keys))+")")
    conn.execute("CREATE TABLE "+identifier(name)+" ("+",".join(decl)+")")

def bundle(root):
    target,_=fixture(root)
    source=root/"source"
    with patch.dict(os.environ,{"DATA_DIR":str(source),"KURTEX_LISTS_DB":str(source/"kurtex-smart-lists.sqlite3")}):
        from backend.storage import smart_lists_store as smart,fleet_sheets_store as fleet,db
        with smart._db() as conn:
            conn.execute("INSERT INTO lists(id,name,fields,created_by) VALUES('qa-list','Synthetic','[]','101')")
            conn.execute("INSERT INTO entries(id,list_id,values_json,updated_by) VALUES('qa-entry','qa-list','{}','101')")
        fleet.init()
        # The application's own tables, so that column types are checked as well.
        from backend.storage import parts_import_jobs,parts_manual_photos,parts_manual_store,parts_visual_store
        parts_manual_store.init()
        parts_import_jobs.init()
        with db.write_tx(source) as conn:
            parts_manual_photos.schema(conn)
            for statement in parts_visual_store.SCHEMA:conn.execute(statement)
        with db.write_tx(source) as conn:
            conn.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by) VALUES('qa-sheet','QA','[]','101')")
            conn.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES('qa-row','qa-sheet',9,'{}')")
            conn.execute("INSERT INTO fleet_sheet_workspace_access VALUES('101','102','2026-12-10')")
            conn.execute("INSERT INTO fleet_sheet_workspace_access_audit VALUES(9,'101','102','grant','2026-12-10')")
            # The catalog uses SQLite binary text order, including mixed case.
            conn.executemany("INSERT INTO fleet_sheets(id,name,columns_json,created_by) VALUES(?,?,'[]','101')",
                             [("qa-z","Zebra"), ("qa-a","alpha"), ("qa-b","alpha")])
            content=b"%PDF-fixture"
            conn.execute("INSERT INTO fleet_sheet_files(id,sheet_id,row_id,actor,name,size,data,kind,actor_name) VALUES('qa-file','qa-sheet','qa-row','101','invoice.pdf',?,?,'invoice','QA')",(len(content),content))
            conn.execute("INSERT INTO parts_verified_identity VALUES('xyz123','Fixture','other','101','2026-12-10')")
            conn.execute("CREATE TABLE parts_deleted_gallery_archive(identity TEXT,photos_json TEXT,"
                         "checked_at REAL,expires_at REAL,archived_at)")
            for _ in range(2):
                conn.execute("INSERT INTO parts_deleted_gallery_archive VALUES('fixture','[]',1.0,2.0,'2026-12-10')")
            for name,columns in aux.PARTS.items():
                key={"parts_visual_assets":"digest","parts_visual_gallery":"identity"}.get(name,"id")
                table(conn,name,[(col,"text") for col in columns.split()],(key,))
    for name in ("kurtex.sqlite3","kurtex-smart-lists.sqlite3"):
        dest=target/name
        if dest.exists():dest.unlink()
        snapshot(source/name,dest)
    with closing(sqlite3.connect(target/security.SOURCE)) as conn:
        with conn:
            for name,(columns,keys) in security.TABLES.items():table(conn,name,columns,keys)
            conn.execute("INSERT INTO settings(key,value) VALUES('fixture',1)")
    for dbname,mapping in aux.SOURCES.items():
        with closing(sqlite3.connect(target/dbname)) as conn:
            with conn:
                for name,columns in mapping.items():
                    names=columns.split()
                    keys=("chat_id","message_id") if name=="web_code_messages" else (names[0],)
                    table(conn,name,[(col,"bigint" if col in ("size","mtime_ns","expires","uid","chat_id","message_id") else "text") for col in names],keys)
    for dbname,mapping in ai.SOURCES.items():
        with closing(sqlite3.connect(target/dbname)) as conn:
            with conn:
                for name,(columns,keys,_) in mapping.items():table(conn,name,columns,keys)
    (target/"ai_media").mkdir();(target/"feedback_uploads").mkdir()
    raw=b"AI fixture original";digest=hashlib.sha256(raw).hexdigest()
    (target/"ai_media"/digest).write_bytes(raw)
    with closing(sqlite3.connect(target/"ai_chats.sqlite3")) as conn:
        with conn:conn.execute("INSERT INTO users VALUES(?,?)",("101",json.dumps([{"id":"fixture","messages":[],"attachments":[{"kind":"file","blob":digest}]}])))
    # Include two recovery copies with duplicate cases and verify that
    # archive counts grow but the live case count and financial totals do not.
    for token in ("test_001", "test_002"):
        snapshot(target/"kurtex.sqlite3", target/(".before-unit-tags-"+token+".sqlite3"))
    from backend.infrastructure.core_domain_migration import SCHEDULE, SCHEDULE_SOURCE
    with closing(sqlite3.connect(target/SCHEDULE_SOURCE)) as conn:
        with conn:
            for name,(columns,keys) in SCHEDULE.items():
                table(conn,name,columns,keys)
    manifest=target/"database-manifest.json"
    manifest.write_text(json.dumps({"files":[{"name":p.name,"size":p.stat().st_size,"sha256":checksum(p)} for p in sorted(target.glob("*.sqlite3"))]}))
    (target/"media-manifest.json").write_text(json.dumps(media_inventory(target,checksum(manifest))))
    (target/"telegram_report_sessions.pickle").write_bytes(pickle.dumps({"user_data":{101:{"report":{"unit":"QA-100"}}},"conversations":{"report":{(101,101):1}}}))
    (target/"mobile").mkdir()
    with closing(sqlite3.connect(target/"mobile/kurtex_push.sqlite3")) as conn:
        with conn:conn.execute("CREATE TABLE fixture(id integer primary key)")
    # One document still in a file, the others never written.
    notes=target/"knowledge_notes.json"
    notes.write_text(json.dumps([{"id":"note-1","title":"Synthetic","body":"Fixture"}]))
    files={filename:{"absent":True} for filename,_ in DOCUMENTS.values()}
    files[notes.name]={"size":notes.stat().st_size,"sha256":checksum(notes)}
    (target/"volume-inventory.json").write_text(json.dumps({"format":1,"write_frozen":True,"files":files}))
    ident=uuid.uuid4().hex
    receipt={"import_id":ident,"database_manifest_sha256":checksum(manifest),"volume_inventory_sha256":checksum(target/"volume-inventory.json"),"writer_shutdown_confirmed":True,"stable_inventory_confirmed":True,"old_deployments_drained":True,"operator_review_reference":"synthetic-fixture"}
    (target/"freeze-receipt.json").write_text(json.dumps(receipt))
    outer=target/"cutover-bundle.json"
    outer.write_text(json.dumps({"format":1,"import_id":ident,"release_sha":"a"*40,"members":{name:checksum(target/name) for name in REQUIRED_FILES}}))
    return target,checksum(outer)

def main():
    if os.getenv("GITHUB_ACTIONS")!="true" or os.getenv("KURTEX_VALIDATION_MODE")!="ci":raise RuntimeError("CI only")
    with tempfile.TemporaryDirectory() as tmp:
        root,digest=bundle(Path(tmp))
        before={p.relative_to(root):checksum(p) for p in root.rglob("*") if p.is_file()}
        with patch.dict(os.environ,{"KURTEX_RUNTIME":"final-import","KURTEX_MAINTENANCE_MODE":"on"}):
            result=run(os.environ["VALIDATION_DATABASE_URL"],root,digest,ci=True)
        assert result["cases"]==4 and result["database_count"]==15 and result["exact_rows_verified"] and result["financial_cents_match"]
        assert result["telegram_sessions"]["user_count"]==1 and result["telegram_sessions"]["conversation_count"]==1
        assert result["legacy_documents"]=={key:"verified_file_imported" if key=="knowledge-notes" else "verified_absent_initialized" for key in DOCUMENTS}
        assert result["application_ready"] is False and result["write_frozen"] is False and result["mobile_push_imported"] is False
        assert before=={p.relative_to(root):checksum(p) for p in root.rglob("*") if p.is_file()}
        print("[FINAL BUNDLE REHEARSAL] "+json.dumps({"cases":result["cases"],"databases":result["database_count"],"archive_records":result["record_count"],"domains":sorted(result["native_domains"]),"telegram_drafts":1,"source_unchanged":True,"application_ready":False,"scope":"synthetic backend bundle; mobile import separately tested"},sort_keys=True),flush=True)
if __name__=="__main__":main()
