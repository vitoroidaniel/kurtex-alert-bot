"""Rehearse the current SQLite case-domain schema on fresh synthetic fixtures."""
from pathlib import Path
import json
import tempfile
from unittest.mock import patch
import uuid

from backend.infrastructure.validation_probe import settings
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.case_domain_migration import source_rows,copy_and_verify
from backend.storage.migration_inventory import checksum

def fixture(root):
    from backend.storage import db,backup_ops,recycle_bin
    from backup_start import snapshot
    from contextlib import closing
    from datetime import datetime,timezone
    source=root/"source";source.mkdir()
    target=root/"snapshot";target.mkdir()
    conn,_=db._ensure_ready(source)
    conn.close()
    with patch.object(backup_ops,"DATA",source):
        backup_ops.install_audit()
    now="2026-12-10T12:00:00+00:00"
    cases=[
        {"id":"synthetic-case-1","status":"reported","source":"workspace","agent_id":101,
         "opened_at":now,"updated_at":now,"reported_at":now,"unit_number":"QA-100","amount":"$1,200.50",
         "board_rank":1.25,"workspace_notes":[{"id":"note-1","text":"Synthetic note\nLine 2","author_id":101,"pinned":True,"created_at":now}],
         "workspace_attachments":[{"id":"file-1","name":"Synthetic invoice.pdf","size":42,"extension":"pdf","category":"proof","proof_type":"invoice","version_num":2,"versions":[{"id":"old-1","version":1},{"id":"new-2","version":2}],"created_at":now}]},
        {"id":"synthetic-case-2","status":"closed","source":"workspace","opened_at":now,"closed_at":now,
         "amount":"500","expenses":[{"type":"Parts","amount":"300.25"},{"type":"Shop repair","amount":"199.75"}]},
        {"id":"synthetic-case-3","status":"reported","source":"workspace","opened_at":now,"repair_amount":"125.75"},
        {"id":"synthetic-case-4","status":"reported","source":"workspace","opened_at":now,"amount":""},
    ]
    with db.write_tx(source) as conn:
        for case in cases:
            conn.execute("""INSERT INTO cases(id,status,agent_id,opened_at,assigned_at,reported_at,closed_at,updated_at,report_msg_id,unit_number,driver_name,group_name,source,workspace_request_id,created_by_id,data_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",db._extract_case_columns(case))
            db.sync_normalized_case_row(conn,case)
            db.append_case_event(conn,case["id"],"created")
        deleted={"id":"synthetic-deleted","amount":"25.00","status":"closed"}
        recycle_bin.archive(conn,deleted["id"],json.dumps(deleted),101,"QA")
    path=target/"kurtex.sqlite3"
    snapshot(source/"kurtex.sqlite3",path)
    manifest=target/"manifest.json"
    manifest.write_text(json.dumps({"files":[{"name":path.name,"size":path.stat().st_size,"sha256":checksum(path)}]}))
    return target,manifest

def run():
    from psycopg import sql
    pg_url,_,private=settings()
    with tempfile.TemporaryDirectory() as folder:
        target,manifest=fixture(Path(folder))
        original=checksum(target/"kurtex.sqlite3")
        records=source_rows(target,manifest)
        schema="kurtex_domain_"+uuid.uuid4().hex
        with Postgres(pg_url,private_only=private) as pg:
            created=False
            try:
                result=copy_and_verify(pg,records,schema)
                created=True
                from backend.infrastructure.postgres_case_reader import PostgresCaseReader
                reader=PostgresCaseReader(pg,schema)
                first=reader.page(limit=2)
                second=reader.page(after=first["next_cursor"],limit=2)
                assert len(first["cases"])==len(second["cases"])==2 and second["next_cursor"] is None
                assert len(reader.page(status="closed")["cases"])==1
                assert reader.get("synthetic-case-1")["amount"]=="$1,200.50"
                assert reader.get("missing-case") is None
                exact = reader.get("synthetic-case-1")
                assert reader.get_case_or_prefix("synthetic-case-1") == (exact, False)
                assert reader.get_case_or_prefix("SYNTHETIC-CASE-1") == (exact, False)
                assert reader.get_case_or_prefix("synthetic-case-") == (None, True)
                assert reader.get_case_or_prefix("synthetic-case-%") == (None, False)
                assert reader.get_case_or_prefix("synthetic_case-1") == (None, False)
                related=reader.related("synthetic-case-1")
                assert len(related["notes"])==len(related["attachments"])==1
                if result["financial_cents"]!=182625 or result["tables"]["cases"]!=4:
                    raise RuntimeError("Financial or case-count fixture mismatch")
                for name in ("case_notes","case_attachments","case_events","financial_audit","case_recycle_bin"):
                    if result["tables"][name]<1:
                        raise RuntimeError("Empty fixture table: "+name)
                # An independent transaction sees the committed import.
                with pg.transaction(read_only=True) as conn:
                    for name,count in result["tables"].items():
                        actual=conn.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(schema,name))).fetchone()["n"]
                        if actual!=count:raise RuntimeError("Committed row-count mismatch")
            finally:
                if created:
                    with pg.transaction() as conn:
                        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        if checksum(target/"kurtex.sqlite3")!=original:
            raise RuntimeError("Source backup changed")
        return dict(result,source_unchanged=True)

if __name__=="__main__":
    try:
        result=run()
    except Exception as exc:
        import os
        if os.environ.get('KURTEX_VALIDATION_MODE')=='ci' and os.environ.get('GITHUB_ACTIONS')=='true':
            import traceback
            traceback.print_exc()
        print("[CASE DOMAIN REHEARSAL] FAILED",type(exc).__name__,flush=True)
        raise SystemExit(1) from None
    print("[CASE DOMAIN REHEARSAL] "+json.dumps(result,sort_keys=True),flush=True)
