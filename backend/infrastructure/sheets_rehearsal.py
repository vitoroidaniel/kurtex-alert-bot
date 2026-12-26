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


def verify_http(pg,schema):
    """Use the shared HTTP contracts and actual migrated PostgreSQL tables."""
    import io
    import secrets
    from concurrent.futures import ThreadPoolExecutor
    from flask import Flask, jsonify, request
    from api.routes import fleet_sheets, smart_lists
    from backend.infrastructure.postgres_smart_lists import PostgresSmartLists
    from backend.infrastructure.postgres_fleet_sheets import PostgresFleetSheets
    app=Flask(__name__)
    app.config.update(TESTING=True,SECRET_KEY=secrets.token_urlsafe(32))
    smart=PostgresSmartLists(pg,schema)
    fleet=PostgresFleetSheets(pg,schema)
    folder=fleet.create_folder("Dispatch","101")
    sheet=fleet.create("Schedule","101",folder["id"])
    assert fleet.folder_contents(folder["id"],"101")["sheets"][0]["id"]==sheet
    assert fleet.effective_access(sheet,"103")=="none"
    assert sheet not in {s["id"] for s in fleet.list_sheets("103",False)}
    assert folder["id"] not in {f["id"] for f in fleet.list_folders("103")}
    assert next(f for f in fleet.list_folders("101") if f["id"]==folder["id"])["sheet_count"]==1
    transfer=fleet.transfer_ownership("folder",folder["id"],"101",True,{"id":"102"},folder["revision"])
    assert transfer["owner_id"]=="102"
    assert fleet.folder_contents(folder["id"],"102")["sheets"][0]["id"]==sheet
    fleet.move_sheet(sheet,None,"101",manager=True)
    grid=("Budget",["Amount","Part"],[["12.50","XYZ"]])
    imported=fleet.import_into_sheet(sheet,grid,"101",True,"append-check")
    assert imported==fleet.import_into_sheet(sheet,grid,"101",True,"append-check")
    fleet.delete_folder(folder["id"],"101",manager=True)
    def actor(*,write=False,manager=False):
        uid=request.headers.get("X-Fixture-UID")
        if uid not in ("101","102","103"):return None,(jsonify(error="Sign in required"),401)
        if manager and uid!="102":return None,(jsonify(error="Manager required"),403)
        if write and request.headers.get("X-Workspace-CSRF")!="fixture":return None,(jsonify(error="CSRF"),403)
        return {"id":uid,"manager":uid=="102","name":"Synthetic "+uid},None
    smart_lists.register(app,actor,repository=smart,user_lookup=lambda uid:{"name":str(uid)})
    users = {n: {"id": n, "role": "developer" if n == 102 else "agent"} for n in (101,102,103)}
    fleet_sheets.register(app,actor,repository=fleet,user_list=lambda:list(users.values()),lookup=users.get)
    def req(method,url,uid="102",status=200,csrf=True,**kwargs):
        headers={"X-Fixture-UID":uid}
        if csrf:headers["X-Workspace-CSRF"]="fixture"
        response=app.test_client().open(url,method=method,headers=headers,**kwargs)
        assert response.status_code==status,(method,url,response.status_code,response.get_json())
        return response.get_json()
    lists="/api/smart-lists"
    fields=[{"label":"Unit","type":"text"},{"label":"Ready","type":"checkbox"}]
    req("POST",lists,uid="101",status=403,json={"name":"QA","fields":fields})
    lid=req("POST",lists,status=201,json={"name":"QA","fields":fields})["id"]
    item=lists+"/"+lid
    eid=req("POST",item+"/entries",uid="101",json={"values":{"f0":"Unit 1","f1":True}})["id"]
    req("PUT",item+"/entries/"+eid,uid="101",json={"values":{"f0":"Unit 2","f1":False}})
    assert req("GET",item)["entries"][0]["values"]["f0"]=="Unit 2"
    assert req("POST",item+"/entries/bulk",uid="101",status=201,json={"entries":[{"f0":"Unit 3","f1":True}]})["count"]==1
    assert req("GET",item)["count"]==2
    req("GET",lists+"/history",uid="101",status=403)
    assert req("GET",lists+"/history")["events"]
    sheets="/api/fleet-sheets"
    access = sheets+"/access"
    req("GET",sheets,uid="101",status=403)
    grant = {"user_id":"101","allowed":True}
    req("PUT",access,json=grant,csrf=False,status=403)
    req("PUT",access,json=grant)
    assert req("GET",access,uid="101")["can_manage"] is False
    req("PUT",access,uid="101",json=grant,status=403)
    req("PUT",access,json={**grant,"allowed":False})
    req("GET",sheets+"/qa-sheet",uid="101",status=403)
    req("PUT",access,json=grant)
    with fleet.read_conn() as con:
        actions=con.execute("SELECT action FROM fleet_sheet_workspace_access_audit WHERE user_id='101' ORDER BY id")
        assert [row["action"] for row in actions] == ["grant","revoke","grant"]
    sid=req("POST",sheets,status=201,json={"name":"Native QA"})["id"]
    item=sheets+"/"+sid
    def detail(uid="102"):return req("GET",item,uid=uid)
    def mutate(payload,uid="102",status=200,csrf=True):return req("PATCH",item,uid=uid,status=status,csrf=csrf,json=payload)
    d=detail()
    assert d["total"]==50 and d["sheet"]["columns"]==[]
    for name,kind,extra in (("Unit","text",{}),("Ready","checkbox",{}),("Status","select",{"options":["Open","Done"]})):
        mutate({"op":"column","name":name,"type":kind,"revision":detail()["sheet"]["revision"],**extra})
    d=detail()
    unit,ready,state=[c["id"] for c in d["sheet"]["columns"]]
    a,b=d["rows"][:2]
    payload={"op":"cell","row":a["id"],"column":unit,"value":"QA-1","revision":a["revision"]}
    mutate(payload,uid="101",csrf=False,status=403)
    def compete(value):
        return app.test_client().patch(item,headers={"X-Fixture-UID":"101","X-Workspace-CSRF":"fixture"},json={**payload,"value":value}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(compete,("QA-1","QA-2")))==[200,409]
    a=detail()["rows"][0]
    changed=mutate({"op":"cell","row":a["id"],"column":ready,"value":True,"revision":a["revision"]},uid="101")
    assert changed["stored_values"][ready] is True
    changed=mutate({"op":"cell","row":a["id"],"column":state,"value":"Done","revision":changed["revision"]},uid="101")
    assert changed["stored_values"][state]=="Done"
    restored=mutate({"op":"restore","row":a["id"],"values":changed["before"],"revision":changed["revision"]},uid="101")
    assert state not in restored["stored_values"]
    d=detail()
    moved=mutate({"op":"move_row","row":a["id"],"target":b["id"],"below":True,"cursor":d["cursor"]})
    assert detail()["rows"][0]["id"]==b["id"]
    mutate({"op":"move_row","cursor":moved["cursor"],**moved["inverse"]})
    assert detail()["rows"][0]["id"]==a["id"]
    d=detail()
    moved=mutate({"op":"reorder_column","column":unit,"target":ready,"after":True,"revision":d["sheet"]["revision"]})
    assert detail()["sheet"]["columns"][0]["id"]==ready
    mutate({"op":"reorder_column","revision":moved["revision"],**moved["inverse"]})
    assert detail()["sheet"]["columns"][0]["id"]==unit
    mutate({"op":"add_rows","count":5})
    assert detail()["total"]==55
    row=detail()["rows"][2]
    styled=mutate({"op":"style","row":row["id"],"column":unit,"style":{"bold":True},"revision":row["revision"]})
    mutate({"op":"delete_row","row":row["id"],"revision":styled["revision"]})
    assert detail()["total"]==54
    mutate({"op":"restore_deleted_row","row":row["id"]})
    recovered=next(r for r in detail()["rows"] if r["id"]==row["id"])
    assert recovered["styles"][unit]["bold"] is True and detail()["total"]==55
    req("PUT",item+"/access",json={"default_level":"read","members":{"103":"none"}})
    mutate({"op":"add_rows","count":1},uid="101",status=403)
    req("GET",item,uid="103",status=403)
    def upload():
        return {"file":(io.BytesIO(b"Unit,Status\nQA-1,Open\nQA-2,Done\n"),"fixture.csv"),"selection":"[0]","token":"fixture-import"}
    imported=req("POST",sheets+"/import-workbook",status=201,data=upload())["sheets"]
    assert imported==req("POST",sheets+"/import-workbook",status=201,data=upload())["sheets"]
    new=req("GET",sheets+"/"+imported[0]["id"])
    assert new["total"]==2
    assert [new["rows"][0]["stored_values"][col["id"]] for col in new["sheet"]["columns"]]==["QA-1","Open"]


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
                verify_http(pg,schema)
                if os.getenv('KURTEX_CI_POSTGRES_CONTAINER'):
                    from backend.infrastructure.postgres_restore_rehearsal import verify_sheets
                    verify_sheets(pg,schema,root)
                return {"native_http_writes":True,"concurrent_autosave_conflict":True,"row_column_undo":True,"import_idempotent":True,
                        "tables_verified":len(result["tables"]),"exact_rows_verified":True,
                        "blob_bytes_preserved":True,"smart_list_order_preserved":True,
                        "deleted_rows_preserved":True,"presence_excluded":True}
            finally:
                with pg.transaction() as conn:
                    conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__=="__main__":
    print("[SHEETS REHEARSAL] "+json.dumps(run(),sort_keys=True))
