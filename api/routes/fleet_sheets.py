"""Authenticated Sheets API; uses existing role and CSRF checks."""
import csv
import io
import zipfile
from datetime import date, datetime
from flask import Blueprint, jsonify, request, send_file
from backend.storage import fleet_sheets_store as store

def register(app, actor):
    bp=Blueprint("fleet_sheets",__name__)
    @bp.route("/api/fleet-sheets",methods=["GET","POST"])
    def collection():
        user,error=actor(write=request.method=="POST",manager=request.method=="POST")
        if error: return error
        if request.method=="GET":
            return jsonify(sheets=store.list_sheets(),can_manage=user["manager"])
        body=request.get_json(silent=True)
        if not isinstance(body,dict): return jsonify(error="Invalid request"),400
        try: return jsonify(id=store.create(body.get("name"),user["id"])),201
        except ValueError as e: return jsonify(error=str(e)),400
    @bp.route("/api/fleet-sheets/<sid>",methods=["GET","PATCH"])
    def item(sid):
        user,error=actor(write=request.method=="PATCH")
        if error: return error
        try:
            if request.method=="GET":
                offset=max(0,request.args.get("offset",0,type=int))
                limit=max(1,min(200,request.args.get("limit",100,type=int)))
                return jsonify(**store.detail(sid,offset,limit,request.args.get('q',''),request.args.get('sort',''),request.args.get('direction','asc'),request.args.get('filter_col','')))
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            return jsonify(store.mutate(sid,body,user["id"],user["manager"],user.get("name","")))
        except store.Missing: return jsonify(error="Sheet or row not found"),404
        except store.Conflict: return jsonify(error="Changed by another agent. Reload and retry."),409
        except PermissionError as e: return jsonify(error=str(e)),403
        except (ValueError,OverflowError) as e: return jsonify(error=str(e)),400
    @bp.route("/api/fleet-sheets/<sid>/events")
    @bp.route("/api/fleet-sheets/<sid>/summary")
    @bp.route("/api/fleet-sheets/<sid>/export")
    def extra(sid):
        user,error=actor()
        if error: return error
        try:
            if request.path.endswith("/events"):
                if not user["manager"]: return jsonify(error="Manager access required"),403
                return jsonify(**store.events(sid,max(0,request.args.get("after",0,type=int))))
            if request.path.endswith("/summary"): return jsonify(**store.summary_fields(sid),columns=store.summary(sid))
            cols,rows=store.export_rows(sid)
            def safe(v):
                if isinstance(v,str) and v.lstrip().startswith(("=","+","-","@")): return "'"+v
                return v
            values=[[safe(c["name"]) for c in cols]]+[[safe(r.get(c["id"])) for c in cols] for r in rows]
            if request.args.get("format")=="xlsx":
                from openpyxl import Workbook
                wb=Workbook(write_only=True)
                ws=wb.create_sheet("Sheet")
                for v in values: ws.append(v)
                out=io.BytesIO(); wb.save(out); out.seek(0)
                return send_file(out,as_attachment=True,download_name="fleet-sheet.xlsx",mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            out=io.StringIO(newline=""); csv.writer(out).writerows(values)
            return send_file(io.BytesIO(out.getvalue().encode("utf-8-sig")),as_attachment=True,download_name="fleet-sheet.csv",mimetype="text/csv")
        except store.Missing: return jsonify(error="Sheet not found"),404
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/sync")
    def sync(sid):
        user,error=actor()
        if error: return error
        try: return jsonify(cursor=store.sync_cursor(sid))
        except store.Missing: return jsonify(error="Sheet not found"),404

    @bp.route("/api/fleet-sheets/<sid>/presence",methods=["POST"])
    def presence(sid):
        user,error=actor(write=True)
        if error: return error
        try: return jsonify(people=store.heartbeat(sid,user["id"],user.get("name",user["id"])))
        except store.Missing: return jsonify(error="Sheet not found"),404

    @bp.route("/api/fleet-sheets/<sid>/notes",methods=["GET","POST"])
    def notes(sid):
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            if request.method=="GET": return jsonify(notes=store.sheet_notes(sid))
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            store.add_sheet_note(sid,user["id"],body.get("message"),user.get("name",""))
            return jsonify(ok=True),201
        except store.Missing: return jsonify(error="Sheet not found"),404
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/notes/<nid>",methods=["DELETE"])
    def delete_note(sid,nid):
        user,error=actor(write=True)
        if error: return error
        try:
            store.delete_sheet_note(sid,nid,user["id"],user["manager"],user.get("name",""))
            return jsonify(ok=True)
        except store.Missing: return jsonify(error="Note not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/conversations",methods=["GET"])
    def conversations(sid):
        user,error=actor()
        if error: return error
        try: return jsonify(**store.all_conversations(sid))
        except store.Missing: return jsonify(error="Sheet not found"),404

    @bp.route("/api/fleet-sheets/<sid>/comments/<cid>",methods=["DELETE"])
    def delete_comment_route(sid,cid):
        user,error=actor(write=True)
        if error: return error
        try:
            store.delete_comment(sid,cid,user["id"],user["manager"],user.get("name",""))
            return jsonify(ok=True)
        except store.Missing: return jsonify(error="Comment not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/files",methods=["GET","POST"])
    def sheet_files(sid):
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            if request.method=="GET":
                kind=request.args.get("kind") or None
                return jsonify(**store.all_files(sid,kind))
            file=request.files.get("file")
            if file is None: raise ValueError("Select a file")
            fid=store.add_sheet_file(sid,user["id"],file.filename,file.stream.read(2*1024*1024+1),request.form.get("kind","attachment"),user.get("name",""))
            return jsonify(ok=True,id=fid),201
        except store.Missing: return jsonify(error="Sheet not found"),404
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/files/<fid>",methods=["GET","DELETE"])
    def sheet_file_item(sid,fid):
        user,error=actor(write=request.method=="DELETE")
        if error: return error
        try:
            if request.method=="DELETE":
                store.delete_file(sid,fid,user["id"],user["manager"],None,user.get("name",""))
                return jsonify(ok=True)
            name,data=store.get_sheet_file(sid,fid)
            return send_file(io.BytesIO(data),as_attachment=True,download_name=name,mimetype="application/octet-stream")
        except store.Missing: return jsonify(error="File not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/summary-fields",methods=["PUT"])
    def summary_fields(sid):
        user,error=actor(write=True,manager=True)
        if error: return error
        try:
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            store.save_summary_fields(sid,body,user["id"])
            return jsonify(**store.summary_fields(sid))
        except store.Missing: return jsonify(error="Sheet not found"),404
        except store.Conflict: return jsonify(error="Sheet changed. Refresh and retry."),409
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/import-xlsx",methods=["POST"])
    def import_xlsx(sid):
        user,error=actor(write=True)
        if error: return error
        try:
            upload=request.files.get("file")
            if upload is None: raise ValueError("Select an Excel file")
            data=upload.stream.read(4*1024*1024+1)
            if len(data)>4*1024*1024: raise ValueError("Excel limit is 4 MiB")
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if len(archive.infolist())>1000 or sum(x.file_size for x in archive.infolist())>32*1024*1024: raise ValueError("Workbook is too large")
            from openpyxl import load_workbook
            wb=load_workbook(io.BytesIO(data),read_only=True,data_only=True)
            try:
                ws=wb.active
                ws.reset_dimensions()
                cols=store.detail(sid,0,1)["sheet"]["columns"]
                it=ws.iter_rows(max_row=2002,max_col=100,values_only=True)
                headers=next(it,())
                lookup={c["name"].strip().casefold():c for c in cols if c["type"]!="formula"}
                matched=[lookup.get(str(h or "").strip().casefold()) for h in headers]
                if not any(matched): raise ValueError("Excel headers must match existing column names")
                incoming=[]
                for row in it:
                    if not any(v is not None for v in row): continue
                    values={}
                    for c,v in zip(matched,row):
                        if c is None or v is None: continue
                        t=c["type"]
                        if t=="checkbox":
                            if v is True or v==1 or str(v).lower() in ("true","yes"): v=True
                            elif v is False or v==0 or str(v).lower() in ("false","no"): v=False
                            else: raise ValueError("Invalid checkbox value")
                        elif t=="date" and isinstance(v,(date,datetime)): v=v.strftime("%Y-%m-%d")
                        elif t=="multiselect": v=[x.strip() for x in str(v).split(",") if x.strip()] or None
                        elif t in ("text","select","case","symbols","link"): v=str(v)
                        elif t=="duration" and type(v) in (int,float) and int(v)==v: v=int(v)
                        values[c["id"]]=v
                    incoming.append(values)
                if not incoming or len(incoming)>2000: raise ValueError("Import 1–2000 rows at a time")
                return jsonify(store.mutate(sid,{"op":"import","rows":incoming},user["id"],user["manager"],user.get("name",""))),201
            finally: wb.close()
        except store.Missing: return jsonify(error="Sheet not found"),404
        except (ValueError,TypeError,OverflowError,zipfile.BadZipFile,KeyError): return jsonify(error="Invalid workbook or row data. Check headers and field types."),400

    @bp.route("/api/fleet-sheets/<sid>/rows/<rid>",methods=["GET","POST"])
    def row_detail(sid,rid):
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            if request.method=="GET": return jsonify(**store.row_details(sid,rid))
            if "file" in request.files:
                file=request.files["file"]
                store.add_file(sid,rid,user["id"],file.filename,file.stream.read(2*1024*1024+1),request.form.get("kind","attachment"),user.get("name",""))
            else:
                body=request.get_json(silent=True)
                if not isinstance(body,dict): return jsonify(error="Invalid request"),400
                store.add_comment(sid,rid,user["id"],body.get("message"),user.get("name",""))
            return jsonify(ok=True),201
        except store.Missing: return jsonify(error="Row not found"),404
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/rows/<rid>/files/<fid>",methods=["GET","DELETE"])
    def download(sid,rid,fid):
        user,error=actor(write=request.method=="DELETE")
        if error: return error
        try:
            if request.method=="DELETE":
                store.delete_file(sid,fid,user["id"],user["manager"],rid,user.get("name",""))
                return jsonify(ok=True)
            name,data=store.get_file(sid,rid,fid)
            return send_file(io.BytesIO(data),as_attachment=True,download_name=name,mimetype="application/octet-stream")
        except store.Missing: return jsonify(error="File not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
    app.register_blueprint(bp)
