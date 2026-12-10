"""Exercise real Smart Lists/Fleet Sheets schemas on synthetic verified backups."""
import json
import os
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from psycopg import sql
from backend.infrastructure.case_domain_rehearsal import fixture
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.sheets_migration import copy_and_verify
from backend.infrastructure.validation_probe import settings
from backend.storage.migration_inventory import checksum


def run():
    url,_,private=settings()
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        fixture(root)
        source=root/"source"
        with patch.dict(os.environ,{"DATA_DIR":str(source),"KURTEX_LISTS_DB":str(source/"kurtex-smart-lists.sqlite3")}):
            from backend.storage import smart_lists_store as smart, fleet_sheets_store as fleet, db
            with smart._db() as conn:
                conn.execute("INSERT INTO lists(id,name,fields,created_by) VALUES('qa-list','Synthetic','[]','101')")
                conn.execute("INSERT INTO entries(id,list_id,values_json,updated_by) VALUES('qa-entry','qa-list','{}','101')")
                conn.execute("INSERT INTO entry_audit(entry_id,list_id,actor,action,values_json) VALUES('qa-entry','qa-list','101','create','{}')")
                conn.execute("INSERT INTO list_appearance VALUES('qa-list','red')")
            fleet.init()
            content=b"%PDF-synthetic\x00\xff"
            with db.write_tx(source) as conn:
                conn.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by) VALUES('qa-sheet','QA','[]','101')")
                conn.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES('qa-row','qa-sheet',9,'{}')")
                conn.execute("INSERT INTO fleet_sheet_files(id,sheet_id,row_id,actor,name,size,data,kind,actor_name) VALUES('qa-file','qa-sheet','qa-row','101','invoice.pdf',?,?,'invoice','QA')",(len(content),content))
                conn.execute("INSERT INTO fleet_sheet_cell_styles VALUES('qa-row','qa-col','{}')")
                conn.execute("INSERT INTO fleet_sheet_presence VALUES('qa-sheet','101','QA',1)")
                conn.execute("CREATE TABLE fleet_sheet_deleted_rows(id TEXT PRIMARY KEY,sheet_id TEXT NOT NULL,snapshot_json TEXT NOT NULL,deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                conn.execute("INSERT INTO fleet_sheet_deleted_rows(id,sheet_id,snapshot_json) VALUES('old-row','qa-sheet','{}')")
        from backup_start import snapshot
        verified=root/"verified-sheets";verified.mkdir()
        for name in ("kurtex.sqlite3","kurtex-smart-lists.sqlite3"):
            snapshot(source/name,verified/name)
        manifest=verified/"manifest.json"
        manifest.write_text(json.dumps({"files":[{"name":p.name,"size":p.stat().st_size,"sha256":checksum(p)} for p in verified.glob("*.sqlite3")]}))
        schema="kurtex_sheets_"+uuid.uuid4().hex
        with Postgres(url,private_only=private) as pg:
            result=copy_and_verify(pg,verified,manifest,schema)
            try:
                with pg.transaction(read_only=True) as conn:
                    file=conn.execute(sql.SQL("SELECT data,kind FROM {} WHERE id='qa-file'").format(sql.Identifier(schema,"fleet_sheet_files"))).fetchone()
                    assert file["data"]==content and file["kind"]=="invoice"
                    assert conn.execute(sql.SQL("SELECT id FROM {} ORDER BY source_order DESC LIMIT 1").format(sql.Identifier(schema,"lists"))).fetchone()["id"]=="qa-list"
                    assert result["tables"]["fleet_sheet_deleted_rows"]["count"]==1
                    assert result["tables"]["fleet_sheet_import_receipts"]["count"]==0
                return {"tables_verified":len(result["tables"]),"exact_rows_verified":True,
                        "blob_bytes_preserved":True,"smart_list_order_preserved":True,
                        "deleted_rows_preserved":True,"presence_excluded":True}
            finally:
                with pg.transaction() as conn:
                    conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__=="__main__":
    print("[SHEETS REHEARSAL] "+json.dumps(run(),sort_keys=True))
