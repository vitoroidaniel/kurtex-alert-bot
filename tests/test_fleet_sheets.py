import os
import tempfile
import unittest
from unittest.mock import patch
from backend.storage import fleet_sheets_store as s

class FleetSheetsTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.env=patch.dict(os.environ,{"DATA_DIR":self.tmp.name})
        self.env.start()
        # Sheets is open only to people with the permission. These tests are about what comes after.
        self.enterContext(patch.object(s,"workspace_access_granted",return_value=True))
        self.sid=s.create("Recall","1")
        for i,(name,kind) in enumerate([("Unit","text"),("Driver","text"),("ETA","date"),("A","checkbox"),("B","checkbox")]):
            self.op({"op":"column","revision":i+1,"name":name,"type":kind})
        self.meta=s.detail(self.sid,0,20)["sheet"]
        self.cols=self.meta["columns"]
    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()
    def op(self,body,manager=True):
        return s.mutate(self.sid,body,"1",manager)
    def test_conflicts_and_filter(self):
        col=self.cols[0]["id"]
        self.op({"op":"import","rows":[{col:"R128"},{col:"R129"}]})
        d=s.detail(self.sid,0,10,"R129")
        self.assertEqual(d["total"],1)
        r=d["rows"][0]
        self.op({"op":"cell","row":r["id"],"column":col,"value":"R130","revision":r["revision"]})
        with self.assertRaises(s.Conflict):
            self.op({"op":"cell","row":r["id"],"column":col,"value":"R131","revision":r["revision"]})
        self.assertEqual(s.detail(self.sid,0,10,"R130")["total"],1)
    def test_rules_comments_and_files(self):
        a,b=[c["id"] for c in self.cols if c["type"]=="checkbox"]
        self.op({"op":"settings","revision":6,"settings":{"views":[],"rules":[{"source":a,"target":b}]}})
        self.op({"op":"row","values":{a:True}})
        r=s.detail(self.sid,0,10)["rows"][0]
        self.assertTrue(r["values"][b])
        s.add_comment(self.sid,r["id"],"1","hello")
        s.add_file(self.sid,r["id"],"1","test.txt",b"hello")
        d=s.row_details(self.sid,r["id"])
        self.assertEqual(d["comments"][0]["message"],"hello")
        self.assertEqual(s.get_file(self.sid,r["id"],d["files"][0]["id"]),("test.txt",b"hello"))
    def test_manager_and_validation(self):
        with self.assertRaises(PermissionError):
            self.op({"op":"archive","revision":6},False)
        with self.assertRaises(ValueError):
            self.op({"op":"row","values":{self.cols[3]["id"]:"true"}})
        self.assertEqual(s.detail(self.sid,0,10)["total"],50)
    def test_calculated_columns(self):
        self.op({"op":"column","revision":6,"name":"A","type":"number"})
        self.op({"op":"column","revision":7,"name":"B","type":"number"})
        cols=s.detail(self.sid,0,10)["sheet"]["columns"]
        a,b=cols[-2]["id"],cols[-1]["id"]
        self.op({"op":"column","revision":8,"name":"Total","type":"formula","formula":{"op":"sum","a":a,"b":b}})
        self.op({"op":"row","values":{a:2,b:3}})
        d=s.detail(self.sid,0,10)
        self.assertEqual(d["rows"][0]["values"][d["sheet"]["columns"][-1]["id"]],5)
        self.assertNotIn(d["sheet"]["columns"][-1]["id"],d["rows"][0]["stored_values"])
    def test_blank_rows_and_paste(self):
        d=s.detail(self.sid,0,100)
        self.assertEqual(d["total"],50)
        self.assertTrue(all(not r["stored_values"] for r in d["rows"]))
        r=d["rows"][0]; c=self.cols[0]["id"]
        self.op({"op":"paste","edits":[{"row":r["id"],"column":c,"revision":r["revision"],"value":"R128"}]})
        r=s.detail(self.sid,0,100)["rows"][0]
        self.op({"op":"style","row":r["id"],"column":c,"revision":r["revision"],"style":{"bold":True,"fill":"green"}})
        self.assertTrue(s.detail(self.sid,0,100)["rows"][0]["styles"][c]["bold"])
        self.op({"op":"add_rows","count":50})
        self.assertEqual(s.detail(self.sid,0,100)["total"],100)
    def test_custom_columns(self):
        sid=s.create("Blank","1")
        d=s.detail(sid,0,100)
        self.assertEqual(d["sheet"]["columns"],[])
        self.assertEqual(d["total"],50)
        self.op({"op":"column","revision":6,"name":"First","type":"text","before":self.cols[0]["id"]})
        d=s.detail(self.sid,0,100)
        c=d["sheet"]["columns"][0]; r=d["rows"][0]
        self.op({"op":"column_properties","revision":7,"column":c["id"],"name":"Renamed","description":"Description","locked":True})
        with self.assertRaises(PermissionError):
            self.op({"op":"cell","row":r["id"],"column":c["id"],"revision":r["revision"],"value":"locked"},False)
        self.op({"op":"cell","row":r["id"],"column":c["id"],"revision":r["revision"],"value":"hello"})
        self.assertEqual(s.detail(self.sid,0,100,"hello","","asc",c["id"])["total"],1)
        self.op({"op":"delete_column","revision":8,"column":c["id"]})
        d=s.detail(self.sid,0,100)
        self.assertNotIn(c["id"],d["rows"][0]["stored_values"])
        self.assertEqual(len(d["sheet"]["columns"]),5)

    def test_creation_description_duration_symbols(self):
        self.op({"op":"column","revision":6,"name":"Duration","type":"duration","description":"Minutes spent"})
        self.op({"op":"column","revision":7,"name":"Status","type":"symbols"})
        d=s.detail(self.sid,0,100); a,b=d["sheet"]["columns"][-2:]
        self.assertEqual(a["description"],"Minutes spent")
        r=d["rows"][0]
        self.op({"op":"paste","edits":[{"row":r["id"],"revision":r["revision"],"column":a["id"],"value":90},{"row":r["id"],"revision":r["revision"],"column":b["id"],"value":"🟢"}]})
        r=s.detail(self.sid,0,100)["rows"][0]
        self.assertEqual(r["values"][a["id"]],90)
        self.assertEqual(r["values"][b["id"]],"🟢")
        with self.assertRaises(ValueError):
            self.op({"op":"cell","row":r["id"],"revision":r["revision"],"column":a["id"],"value":-1})
        with self.assertRaises(ValueError):
            self.op({"op":"cell","row":r["id"],"revision":r["revision"],"column":b["id"],"value":"bad"})

    def test_presence_notes_invoices_and_summary(self):
        self.assertEqual(s.heartbeat(self.sid,"1","Alice"),[{"actor":"1","name":"Alice"}])
        self.assertEqual(len(s.heartbeat(self.sid,"2","Bob")),2)
        other=s.create("Other","1")
        self.assertEqual(len(s.heartbeat(other,"2","Bob")),1)
        s.add_sheet_note(self.sid,"1","Sheet-level note")
        self.assertEqual(s.sheet_notes(self.sid)[0]["message"],"Sheet-level note")
        self.assertEqual(s.sheet_notes(other),[])
        row=s.detail(self.sid,0,10)["rows"][0]
        s.add_file(self.sid,row["id"],"1","invoice.pdf",b"sample","invoice")
        self.assertEqual(s.row_details(self.sid,row["id"])["files"][0]["kind"],"invoice")
        self.op({"op":"cell","row":row["id"],"revision":row["revision"],"column":self.cols[3]["id"],"value":True})
        fields=[{"id":"one","name":"Completed","mode":"checked","column":self.cols[3]["id"]},{"id":"two","name":"Project","mode":"text","value":"Recall"}]
        s.save_summary_fields(self.sid,{"revision":6,"fields":fields},"1")
        data=s.summary_fields(self.sid)
        self.assertEqual(data["revision"],7)
        self.assertEqual([f["result"] for f in data["fields"]],[1,"Recall"])
        with self.assertRaises(s.Conflict):
            s.save_summary_fields(self.sid,{"revision":6,"fields":[]},"2")
        with self.assertRaises(ValueError):
            self.op({"op":"delete_column","column":self.cols[3]["id"],"revision":7})
        self.assertGreater(s.sync_cursor(self.sid),0)

    def test_new_column_elements_and_rich_styles(self):
        self.op({"op":"column","revision":6,"name":"Tags","type":"multiselect","options":["Urgent","Warranty","Tow"],"option_colors":{"Urgent":"red","Warranty":"blue"}})
        self.op({"op":"column","revision":7,"name":"Portal","type":"link"})
        self.op({"op":"column","revision":8,"name":"Priority","type":"symbols","symbol_set":"priority"})
        d=s.detail(self.sid,0,10)
        tags,portal,prio=d["sheet"]["columns"][-3:]
        self.assertEqual(tags["option_colors"],{"Urgent":"red","Warranty":"blue"})
        self.assertEqual(prio["symbol_set"],"priority")
        r=d["rows"][0]
        self.op({"op":"cell","row":r["id"],"revision":r["revision"],"column":tags["id"],"value":["Urgent","Tow","Urgent"]})
        r=s.detail(self.sid,0,10)["rows"][0]
        self.assertEqual(r["values"][tags["id"]],["Urgent","Tow"])
        self.op({"op":"cell","row":r["id"],"revision":r["revision"],"column":portal["id"],"value":"https://example.com/truck"})
        r=s.detail(self.sid,0,10)["rows"][0]
        self.assertEqual(r["values"][portal["id"]],"https://example.com/truck")
        with self.assertRaises(ValueError):
            self.op({"op":"cell","row":r["id"],"revision":r["revision"],"column":portal["id"],"value":"javascript:alert(1)"})
        self.op({"op":"cell","row":r["id"],"revision":r["revision"],"column":prio["id"],"value":"High"})
        r=s.detail(self.sid,0,10)["rows"][0]
        self.assertEqual(r["values"][prio["id"]],"High")
        self.op({"op":"style","row":r["id"],"revision":r["revision"],"column":tags["id"],"style":{"color":"purple","fill":"teal","font":"Verdana","size":22,"valign":"bottom","number_format":"number"}})
        st=s.detail(self.sid,0,10)["rows"][0]["styles"][tags["id"]]
        self.assertEqual(st["color"],"purple")
        self.assertEqual(st["valign"],"bottom")

    def test_unified_conversations_and_sheet_files(self):
        r=s.detail(self.sid,0,10)["rows"][0]
        self.op({"op":"cell","row":r["id"],"revision":r["revision"],"column":self.cols[0]["id"],"value":"R128"})
        s.add_comment(self.sid,r["id"],"1","Row comment","Alice")
        s.add_sheet_note(self.sid,"2","Sheet wide note","Bob")
        conv=s.all_conversations(self.sid)["items"]
        self.assertEqual(len(conv),2)
        self.assertEqual({c["scope"] for c in conv},{"row","sheet"})
        row_item=next(c for c in conv if c["scope"]=="row")
        self.assertEqual(row_item["actor_name"],"Alice")
        self.assertEqual(row_item["row_preview"],"R128")
        s.add_file(self.sid,r["id"],"1","row.pdf",b"abc","attachment","Alice")
        fid=s.add_sheet_file(self.sid,"2","sheet.pdf",b"xyz","attachment","Bob")
        files=s.all_files(self.sid,"attachment")
        self.assertEqual(len(files["files"]),2)
        self.assertEqual(files["used_bytes"],6)
        self.assertEqual(s.get_sheet_file(self.sid,fid),("sheet.pdf",b"xyz"))
        detail_row=s.detail(self.sid,0,10)["rows"][0]
        self.assertEqual(detail_row["comment_count"],1)
        self.assertEqual(detail_row["file_count"],1)
        with self.assertRaises(PermissionError):
            s.delete_file(self.sid,fid,"1",False)
        s.delete_file(self.sid,fid,"2",False)
        self.assertEqual(len(s.all_files(self.sid,"attachment")["files"]),1)
        s.delete_comment(self.sid,row_item["id"],"1",False)
        self.assertEqual(s.detail(self.sid,0,10)["rows"][0]["comment_count"],0)

    def test_sheet_access_permissions(self):
        self.assertEqual(s.effective_access(self.sid,"300",False),"full")
        s.save_access(self.sid,{"default_level":"read","members":{"301":"limited","302":"none","303":"full"}},"1","Admin")
        self.assertEqual(s.effective_access(self.sid,"1",True),"admin")
        self.assertEqual(s.effective_access(self.sid,"300",False),"read")
        self.assertEqual(s.effective_access(self.sid,"301",False),"limited")
        self.assertEqual(s.effective_access(self.sid,"302",False),"none")
        self.assertEqual(s.effective_access(self.sid,"303",False),"full")
        # Agent with "none" doesn't see the sheet in list_sheets
        self.assertEqual([x["id"] for x in s.list_sheets("302",False)],[])
        self.assertEqual(s.list_sheets("300",False)[0]["access_level"],"read")
        # Updating views/rules preserves access settings
        rev=s.detail(self.sid,0,1)["sheet"]["revision"]
        self.op({"op":"settings","revision":rev,"settings":{"views":[{"name":"All","q":"","sort":"","direction":"asc"}],"rules":[]}})
        self.assertEqual(s.get_access(self.sid)["access"]["default_level"],"read")
        self.assertEqual(s.get_access(self.sid)["access"]["members"]["301"],"limited")


    def test_full_editor_column_permissions(self):
        def edit(body, actor="300"):
            rev=s.detail(self.sid,0,1)["sheet"]["revision"]
            return s.mutate(self.sid,{**body,"revision":rev},actor,False)
        edit({"op":"column","name":"Agent column","type":"text"})
        cols=s.detail(self.sid,0,1)["sheet"]["columns"]
        cid=cols[-1]["id"]
        edit({"op":"column_properties","column":cid,"name":"Agent edit","description":"Shared column"})
        edit({"op":"resize_column","column":cid,"width":220})
        edit({"op":"reorder_column","column":cid,"delta":-1})
        edit({"op":"format","column":cid,"format":{"align":"center"}})
        edit({"op":"rename","name":"Renamed by agent"})
        edit({"op":"settings","settings":{"views":[{"name":"All","q":"","sort":"","direction":"asc"}],"rules":[]}})
        for denied in [
            {"op":"archive"}, {"op":"delete_column","column":cid},
            {"op":"column","name":"Locked","type":"text","locked":True},
            {"op":"column_properties","column":cid,"locked":True},
            {"op":"settings","settings":{"views":[],"rules":[{"source":self.cols[3]["id"],"target":self.cols[4]["id"]}]}},
        ]:
            with self.assertRaises(PermissionError):
                edit(denied)
        rev=s.detail(self.sid,0,1)["sheet"]["revision"]
        self.op({"op":"column_properties","column":cid,"locked":True,"revision":rev})
        for denied in [{"op":"column_properties","column":cid,"locked":False},{"op":"format","column":cid,"format":{}}]:
            with self.assertRaises(PermissionError):
                edit(denied)
        s.save_access(self.sid,{"default_level":"read","members":{"301":"limited","302":"none","303":"full"}},"1")
        for uid in ("300","301","302"):
            with self.assertRaises(PermissionError):
                edit({"op":"column","name":"Blocked","type":"text"},uid)
        edit({"op":"column","name":"Allowed","type":"text"},"303")
        self.assertEqual(s.effective_access(self.sid,"302",False),"none")

    def test_sheets_api_full_editor_permissions(self):
        from flask import Flask, jsonify, request
        from api.routes.fleet_sheets import register
        app=Flask(__name__)
        def actor(write=False,manager=False):
            if manager:
                return None,(jsonify(error="Manager access required"),403)
            return {"id":request.headers.get("X-Test-Actor","300"),"name":"Agent","manager":False},None
        register(app,actor)
        client=app.test_client()
        created=client.post("/api/fleet-sheets",json={"name":"Agent sheet"})
        self.assertEqual(created.status_code,201)
        sid=created.get_json()["id"]
        route="/api/fleet-sheets/"+sid
        self.assertEqual(client.patch(route,json={"op":"column","revision":1,"name":"Status","type":"text"}).status_code,200)
        rev=client.get(route).get_json()["sheet"]["revision"]
        self.assertEqual(client.patch(route,json={"op":"archive","revision":rev}).status_code,403)
        self.assertEqual(client.put(route+"/access",json={"default_level":"full","members":{}}).status_code,403)
        s.save_access(sid,{"default_level":"limited","members":{"301":"read","302":"none"}},"1")
        rev=s.detail(sid,0,1)["sheet"]["revision"]
        for uid in ("300","301","302"):
            self.assertEqual(client.patch(route,json={"op":"column","revision":rev,"name":"Denied","type":"text"},headers={"X-Test-Actor":uid}).status_code,403)


    def test_sheets_stay_closed_without_the_permission(self):
        from flask import Flask
        from api.routes.fleet_sheets import register
        app=Flask(__name__)
        register(app,lambda **kw:({"id":"300","name":"Agent","manager":True},None))
        with patch.object(s,"workspace_access_granted",return_value=False),patch("backend.storage.user_store.get_user",return_value={"role":"agent"}):
            for method,path in (("GET","/api/fleet-sheets"),("GET","/api/fleet-sheets/access"),("POST","/api/fleet-sheets")):
                self.assertEqual(app.test_client().open(path,method=method,json={}).status_code,403,path)

    def test_custom_dropdown_option_colors(self):
        rev=s.detail(self.sid,0,1)["sheet"]["revision"]
        self.op({"op":"column","revision":rev,"name":"Status","type":"select","options":["Open","Waiting","Done"],"option_colors":{"Open":"#A1B2C3","Waiting":"#abc","Done":"green","Unknown":"#123456"}})
        d=s.detail(self.sid,0,1)["sheet"]
        col=d["columns"][-1]
        self.assertEqual(col["option_colors"],{"Open":"#a1b2c3","Waiting":"#aabbcc","Done":"green"})
        self.op({"op":"column_properties","revision":d["revision"],"column":col["id"],"option_colors":{"Open":"#123456","Waiting":"url(evil)","Done":["red"]}})
        self.assertEqual(s.detail(self.sid,0,1)["sheet"]["columns"][-1]["option_colors"],{"Open":"#123456"})


    def test_move_row_and_conflict_safe_inverse(self):
        d=s.detail(self.sid,0,10);a,b,c=d["rows"][:3]
        result=self.op({"op":"move_row","row":a["id"],"target":c["id"],"below":True,"cursor":d["cursor"]},False)
        self.assertEqual([r["id"] for r in s.detail(self.sid,0,10)["rows"][:3]],[b["id"],c["id"],a["id"]])
        with self.assertRaises(s.Conflict):
            self.op({"op":"move_row",**result["inverse"],"cursor":d["cursor"]},False)
        self.op({"op":"move_row",**result["inverse"],"cursor":result["cursor"]},False)
        self.assertEqual([r["id"] for r in s.detail(self.sid,0,10)["rows"][:3]],[a["id"],b["id"],c["id"]])

    def test_atomic_paste_and_restore(self):
        a,b=s.detail(self.sid,0,2)["rows"];col=self.cols[0]["id"]
        result=self.op({"op":"paste","edits":[{"row":a["id"],"column":col,"value":"A","revision":a["revision"]},{"row":b["id"],"column":col,"value":"B","revision":b["revision"]}]})
        self.assertEqual([r["values"][col] for r in s.detail(self.sid,0,2)["rows"]],["A","B"])
        inv=self.op({"op":"restore_rows","rows":result["undo_rows"]})
        self.assertEqual([r["stored_values"] for r in s.detail(self.sid,0,2)["rows"]],[{},{}])
        self.op({"op":"restore_rows","rows":inv["undo_rows"]})
        self.assertEqual([r["values"][col] for r in s.detail(self.sid,0,2)["rows"]],["A","B"])
        with self.assertRaises(s.Conflict):
            self.op({"op":"restore_rows","rows":result["undo_rows"]})

    def test_recover_deleted_row_and_protect_notes(self):
        r=s.detail(self.sid,0,2)["rows"][0];col=self.cols[0]["id"]
        d=self.op({"op":"cell","row":r["id"],"column":col,"value":"Keep me","revision":r["revision"]})
        self.op({"op":"delete_row","row":r["id"],"revision":d["revision"]})
        self.op({"op":"restore_deleted_row","row":r["id"]})
        restored=s.detail(self.sid,0,2)["rows"][0]
        self.assertEqual(restored["id"],r["id"])
        self.assertEqual(restored["values"][col],"Keep me")
        s.add_comment(self.sid,r["id"],"1","Preserve this note")
        with self.assertRaises(ValueError):
            self.op({"op":"delete_row","row":r["id"],"revision":restored["revision"]})

    def test_new_sheet_import_is_atomic_and_idempotent(self):
        data=[("Imported",["Unit","Notes"],[["00123","hello"],[None,"world"]])]
        first=s.import_new_sheets(data,"1","token-one")
        self.assertEqual(first,s.import_new_sheets(data,"1","token-one"))
        d=s.detail(first[0]["id"],0,10)
        self.assertEqual(d["total"],2)
        self.assertEqual(d["rows"][0]["values"][d["sheet"]["columns"][0]["id"]],"00123")
        self.assertEqual(s.detail(self.sid,0,1)["total"],50)
        with self.assertRaises(ValueError):
            s.import_new_sheets([data[0],("Bad",["A"],[["x","y"]])],"1","bad-token")
        self.assertEqual(len([v for v in s.list_sheets("1",True) if v["name"]=="Imported"]),1)

    def test_workbook_preview_and_selected_import(self):
        import io
        from flask import Flask
        from openpyxl import Workbook
        from api.routes.fleet_sheets import register
        app=Flask(__name__)
        register(app,lambda **kw:({"id":"1","name":"Agent","manager":False},None))
        wb=Workbook();wb.active.title="First";wb.active.append(["Unit","Status"]);wb.active.append(["00123","Open"])
        ws=wb.create_sheet("Second");ws.append(["Name"]);ws.append(["Item"])
        out=io.BytesIO();wb.save(out);raw=out.getvalue()
        client=app.test_client()
        def submit(**extra):
            return client.post("/api/fleet-sheets/import-workbook",data={"file":(io.BytesIO(raw),"export.xlsx"),**extra})
        p=submit(preview="1")
        self.assertEqual(p.status_code,200,p.get_json())
        self.assertEqual([w["name"] for w in p.get_json()["worksheets"]],["First","Second"])
        d=submit(selection="[1]",token="workbook-test")
        self.assertEqual(d.status_code,201,d.get_json())
        self.assertEqual([w["name"] for w in d.get_json()["sheets"]],["Second"])
        self.assertEqual(submit(selection="[1]",token="workbook-test").get_json(),d.get_json())


    def test_workbook_import_into_blank_sheet_and_retry(self):
        import io
        from flask import Flask
        from api.routes.fleet_sheets import register
        sid=s.create("Blank import","1")
        app=Flask(__name__)
        register(app,lambda **kw:({"id":"1","name":"Agent","manager":False},None))
        client=app.test_client()
        raw=b"Unit;Driver;Amount\n00123;Alice;14.5\n00456;Bob;20\n"
        def submit(**extra):
            return client.post("/api/fleet-sheets/import-workbook",data={"file":(io.BytesIO(raw),"export.csv"),**extra})
        p=submit(preview="1")
        self.assertEqual(p.status_code,200,p.get_json())
        self.assertEqual(p.get_json()["worksheets"][0]["headers"],["Unit","Driver","Amount"])
        r=submit(target=sid,selection="[0]",token="blank-import")
        self.assertEqual(r.status_code,201,r.get_json())
        self.assertEqual(r.get_json()["sheets"][0]["id"],sid)
        self.assertEqual(r.get_json()["sheets"][0]["created_columns"],3)
        self.assertEqual(submit(target=sid,selection="[0]",token="blank-import").get_json(),r.get_json())
        d=s.detail(sid,0,100)
        cols=d["sheet"]["columns"]
        self.assertEqual([c["name"] for c in cols],["Unit","Driver","Amount"])
        self.assertEqual(d["rows"][0]["values"][cols[0]["id"]],"00123")
        self.assertEqual(d["rows"][1]["values"][cols[2]["id"]],20)
        self.assertEqual(sum(bool(row["stored_values"]) for row in d["rows"]),2)

    def test_import_mapping_and_atomic_rollback(self):
        unit=self.cols[0]["id"]
        self.op({"op":"row","values":{unit:"Existing"}})
        result=s.import_into_sheet(self.sid,("Imported",["Truck","Notes"],[["00123","New"]]),"1",False,"mapping-token",mapping=[unit,"new"])
        self.assertEqual(result[0]["created_columns"],1)
        d=s.detail(self.sid,0,100)
        self.assertEqual(d["rows"][0]["values"][unit],"Existing")
        self.assertEqual(d["rows"][1]["values"][unit],"00123")
        before=d["sheet"]
        with self.assertRaisesRegex(ValueError,"Data row 1, column 'ETA'"):
            s.import_into_sheet(self.sid,("Bad",["New column","ETA"],[["x","bad date"]]),"1",False,"bad-date")
        self.assertEqual(s.detail(self.sid,0,100)["sheet"],before)
        s.save_access(self.sid,{"default_level":"read","members":{}},"1")
        with self.assertRaises(PermissionError):
            s.import_into_sheet(self.sid,("Denied",["A"],[["x"]]),"2",False,"denied")

    def test_excel_into_existing_blank_sheet(self):
        import io
        from flask import Flask
        from openpyxl import Workbook
        from api.routes.fleet_sheets import register
        sid=s.create("Excel destination","1")
        wb=Workbook()
        wb.active.title="Empty"
        ws=wb.create_sheet("Data")
        ws.append(["Unit","Driver"])
        ws.append(["0007","Agent"])
        ws.cell(20000,120).number_format="0"
        buf=io.BytesIO();wb.save(buf);raw=buf.getvalue()
        app=Flask(__name__)
        register(app,lambda **kw:({"id":"1","name":"Agent","manager":False},None))
        client=app.test_client()
        r=client.post("/api/fleet-sheets/import-workbook",data={"file":(io.BytesIO(raw),"export.xlsx"),"target":sid,"selection":"[0]","token":"excel-blank"})
        self.assertEqual(r.status_code,201,r.get_json())
        d=s.detail(sid,0,100)
        self.assertEqual([c["name"] for c in d["sheet"]["columns"]],["Unit","Driver"])
        self.assertEqual(d["rows"][0]["values"][d["sheet"]["columns"][0]["id"]],"0007")

    def test_folder_permissions_and_sheet_visibility(self):
        f=s.create_folder("Maintenance","owner",{"default_level":"none","members":{"reader":"read","editor":"edit","creator":"create","delegate":"manage"}})
        fid=f["id"]
        sid=s.create("Trucks","owner",fid)
        self.assertEqual(s.detail(sid,0,1)["sheet"]["folder_id"],fid)
        self.assertEqual(s.effective_access(sid,"reader"),"read")
        self.assertEqual(s.effective_access(sid,"editor"),"full")
        self.assertEqual(s.effective_access(sid,"unknown"),"none")
        self.assertNotIn(sid,[x["id"] for x in s.list_sheets("unknown",False)])
        self.assertIn(sid,[x["id"] for x in s.list_sheets("reader",False)])
        self.assertFalse(s.list_folders("unknown"))
        for user in ("reader","editor","unknown"):
            with self.assertRaises(PermissionError): s.create("Denied",user,fid)
        s.create("Allowed","creator",fid)
        with self.assertRaises(PermissionError):
            s.mutate(sid,{"op":"column","revision":1,"name":"Unit","type":"text"},"reader",False)
        with self.assertRaises(PermissionError): s.update_folder(fid,{"revision":1,"name":"Denied"},"creator")
        changed=s.update_folder(fid,{"revision":1,"name":"New name","access":{"default_level":"none","members":{}}},"delegate")
        self.assertEqual(changed["name"],"New name")
        self.assertEqual(s.effective_access(sid,"reader"),"none")
        self.assertEqual(s.effective_access(sid,"owner"),"full")
        self.assertEqual(s.effective_access(sid,"unknown",True),"admin")
        with self.assertRaises(ValueError): s.delete_folder(fid,"owner")

    def test_workspace_description_and_sheet_catalog_dates(self):
        f=s.create_folder("Directory","owner")
        updated=s.update_folder(f["id"],{"revision":f["revision"],"description":"Maintenance tracking"},"owner")
        self.assertEqual(updated["description"],"Maintenance tracking")
        sid=s.create("List","owner",f["id"])
        data=s.folder_contents(f["id"],"owner")
        self.assertEqual(data["folder"]["description"],"Maintenance tracking")
        self.assertEqual(data["sheets"][0]["id"],sid)
        self.assertTrue(data["sheets"][0]["created_at"])
        self.assertTrue(data["sheets"][0]["modified_at"])
        self.assertTrue(next(x for x in s.list_sheets("owner",False) if x["id"]==sid)["created_at"])

    def test_ownership_transfer_permissions_history_and_creator_preservation(self):
        from flask import Flask
        from api.routes.fleet_sheets import register
        from backend.storage.db import read_conn
        fid=s.create_folder("Shared","101",{"default_level":"none","members":{"102":"edit","104":"manage"}})["id"]
        sid=s.create("Visible","101",fid)
        current={"id":"101","name":"Original","manager":False}
        profiles=[{"id":i,"name":"Agent "+str(i),"role":"agent"} for i in (101,102,103,104)]
        app=Flask(__name__)
        register(app,lambda **kw:(current,None))
        client=app.test_client()
        sheet_url="/api/fleet-sheets/"+sid+"/ownership"
        folder_url="/api/fleet-sheets/folders/"+fid+"/ownership"
        with patch("backend.storage.user_store.get_all_user_dicts",return_value=profiles):
            opt=client.get(sheet_url).get_json()
            self.assertEqual(opt["owner_id"],"101")
            self.assertEqual({p["id"] for p in opt["users"]},{"102","104"})
            self.assertEqual(client.put(sheet_url,json={"owner_id":"103","revision":opt["revision"]}).status_code,400)
            self.assertEqual(client.put(sheet_url,json={"owner_id":"102","revision":opt["revision"]+1}).status_code,409)
            self.assertEqual(client.put(sheet_url,json={"owner_id":"102","revision":opt["revision"]}).status_code,200)
            self.assertEqual(client.get(sheet_url).status_code,403)
            row=s.detail(sid,0,10)["sheet"]
            self.assertEqual((row["created_by"],row["owner_id"]),("101","102"))
            current["id"]="104"
            self.assertEqual(client.get(folder_url).status_code,403)
            self.assertEqual(client.put(folder_url,json={"owner_id":"103","revision":1}).status_code,403)
            current["id"]="101"
            opt=client.get(folder_url).get_json()
            self.assertEqual(client.put(folder_url,json={"owner_id":"102","revision":opt["revision"]}).status_code,200)
            self.assertEqual(client.get(folder_url).status_code,403)
            self.assertEqual(client.get("/api/fleet-sheets/folders/"+fid+"/sheets").status_code,403)
            current["id"]="102"
            data=client.get("/api/fleet-sheets/folders/"+fid+"/sheets").get_json()
            self.assertEqual((data["folder"]["created_by"],data["folder"]["owner_id"]),("101","102"))
            self.assertEqual(data["folder"]["access_level"],"manage")
            self.assertEqual(data["sheets"][0]["owner_id"],"102")
            current["id"]="103"
            self.assertEqual(client.get(sheet_url).status_code,403)
            current["manager"]=True
            self.assertEqual(client.get(folder_url).status_code,200)
        with read_conn() as db:
            events=db.execute("SELECT resource_type,previous_owner,new_owner,actor FROM fleet_sheet_ownership_audit ORDER BY id").fetchall()
            self.assertEqual([tuple(r) for r in events],[("sheet","101","102","101"),("folder","101","102","101")])

    def test_creator_metadata_resolves_visible_records_without_changing_ownership(self):
        from flask import Flask
        from api.routes.fleet_sheets import register
        fid=s.create_folder("Shared","101",{"default_level":"none","members":{"102":"read"}})["id"]
        sid=s.create("Visible","101",fid)
        s.create_folder("Private","103")
        current={"id":"102","name":"Reader","manager":False}
        app=Flask(__name__)
        register(app,lambda **kw:(current,None))
        client=app.test_client()
        profiles=[
            {"id":101,"name":"Example Creator","username":"creator"},
            {"id":102,"name":"Reader"},
            {"id":103,"name":"Private Creator"},
        ]
        with patch("backend.storage.user_store.get_all_user_dicts",return_value=profiles):
            folders=client.get("/api/fleet-sheets/folders").get_json()["folders"]
            self.assertEqual([row["id"] for row in folders],[fid])
            self.assertEqual(str(folders[0]["created_by"]),"101")
            self.assertEqual(folders[0]["created_by_name"],"Example Creator")
            result=client.get("/api/fleet-sheets/folders/"+fid+"/sheets")
            self.assertEqual(result.status_code,200)
            row=result.get_json()["sheets"][0]
            self.assertEqual(row["id"],sid)
            self.assertEqual(str(row["created_by"]),"101")
            self.assertEqual(row["created_by_name"],"Example Creator")
            self.assertEqual(row["created_by_username"],"creator")
            catalog=client.get("/api/fleet-sheets").get_json()["sheets"]
            self.assertEqual(next(r for r in catalog if r["id"]==sid)["created_by_name"],"Example Creator")

    def test_folder_contents_endpoint_respects_owner_and_sheet_access(self):
        from flask import Flask
        from api.routes.fleet_sheets import register
        fid=s.create_folder("Test","owner",{"default_level":"none","members":{"reader":"read"}})["id"]
        sid=s.create("Test list","owner",fid)
        s.create("Unrelated","owner")
        current={"id":"owner","name":"Owner","manager":False}
        app=Flask(__name__)
        register(app,lambda **kw:(current,None))
        client=app.test_client()
        url="/api/fleet-sheets/folders/"+fid+"/sheets"
        result=client.get(url)
        self.assertEqual(result.status_code,200,result.get_json())
        self.assertEqual([row["id"] for row in result.get_json()["sheets"]],[sid])
        self.assertEqual(client.get("/api/fleet-sheets/"+sid).status_code,200)
        current["id"]="reader"
        self.assertEqual(client.get(url).get_json()["sheets"][0]["access_level"],"read")
        current["id"]="outsider"
        self.assertEqual(client.get(url).status_code,403)
        current["manager"]=True
        self.assertEqual(client.get(url).status_code,200)

    def test_folder_import_move_and_direct_access(self):
        import io
        from flask import Flask
        from api.routes.fleet_sheets import register
        f=s.create_folder("Private","owner",{"default_level":"none","members":{"reader":"read","creator":"create"}})
        fid=f["id"]
        sid=s.create("Existing","owner")
        with self.assertRaises(PermissionError): s.move_sheet(sid,fid,"owner")
        s.move_sheet(sid,fid,"admin",True)
        self.assertEqual(s.effective_access(sid,"unknown"),"none")
        current={"id":"reader","name":"Reader","manager":False}
        app=Flask(__name__)
        register(app,lambda **kw:(current,None))
        c=app.test_client()
        self.assertEqual(c.get("/api/fleet-sheets/"+sid).status_code,200)
        self.assertEqual(c.post("/api/fleet-sheets",json={"name":"Denied","folder_id":fid}).status_code,403)
        def submit(token):
            return c.post("/api/fleet-sheets/import-workbook",data={"file":(io.BytesIO(b"Unit,Driver\n001,Alex\n"),"data.csv"),"folder_id":fid,"selection":"[0]","token":token})
        self.assertEqual(submit("denied").status_code,403)
        current["id"]="creator"
        r=submit("allowed")
        self.assertEqual(r.status_code,201,r.get_json())
        imported=r.get_json()["sheets"][0]["id"]
        self.assertEqual(s.detail(imported,0,1)["sheet"]["folder_id"],fid)
        current["id"]="unknown"
        self.assertEqual(c.get("/api/fleet-sheets/"+sid).status_code,403)
        self.assertEqual(c.get("/api/fleet-sheets/folders/"+fid).status_code,404)
        s.move_sheet(sid,None,"admin",True)
        self.assertIsNone(s.detail(sid,0,1)["sheet"]["folder_id"])

    def test_direct_column_move_undo_and_conflict(self):
        before=s.detail(self.sid,0,1)["sheet"]
        a,b,c,*tail=[x["id"] for x in before["columns"]]
        moved=self.op({"op":"reorder_column","column":a,"target":c,"after":True,"revision":before["revision"]},False)
        self.assertEqual([x["id"] for x in s.detail(self.sid,0,1)["sheet"]["columns"]],[b,c,a,*tail])
        with self.assertRaises(s.Conflict):
            self.op({"op":"reorder_column",**moved["inverse"],"revision":before["revision"]},False)
        restored=self.op({"op":"reorder_column",**moved["inverse"],"revision":moved["revision"]},False)
        self.assertEqual([x["id"] for x in s.detail(self.sid,0,1)["sheet"]["columns"]],[a,b,c,*tail])
        self.op({"op":"reorder_column",**restored["inverse"],"revision":restored["revision"]},False)
        self.assertEqual([x["id"] for x in s.detail(self.sid,0,1)["sheet"]["columns"]],[b,c,a,*tail])

    def test_fill_range_rejects_conflict_atomically(self):
        col=self.cols[0]["id"]
        a,b,c=s.detail(self.sid,0,3)["rows"]
        changed=self.op({"op":"cell","row":c["id"],"column":col,"value":"Other agent","revision":c["revision"]})
        with self.assertRaises(s.Conflict):
            self.op({"op":"paste","edits":[{"row":b["id"],"column":col,"value":"Fill","revision":b["revision"]},{"row":c["id"],"column":col,"value":"Fill","revision":c["revision"]}]})
        fresh=s.detail(self.sid,0,3)["rows"]
        self.assertEqual(fresh[1]["stored_values"],{})
        self.assertEqual(fresh[2]["values"][col],"Other agent")
        self.assertEqual(fresh[2]["revision"],changed["revision"])
