"""Authenticated Sheets API; uses existing role and CSRF checks."""
import csv
import io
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
                return jsonify(**store.detail(sid,offset,limit,request.args.get('q',''),request.args.get('sort',''),request.args.get('direction','asc')))
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            return jsonify(store.mutate(sid,body,user["id"],user["manager"]))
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
            if request.path.endswith("/events"): return jsonify(**store.events(sid,max(0,request.args.get("after",0,type=int))))
            if request.path.endswith("/summary"): return jsonify(columns=store.summary(sid))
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

    @bp.route("/api/fleet-sheets/<sid>/rows/<rid>",methods=["GET","POST"])
    def row_detail(sid,rid):
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            if request.method=="GET": return jsonify(**store.row_details(sid,rid))
            if "file" in request.files:
                file=request.files["file"]
                store.add_file(sid,rid,user["id"],file.filename,file.stream.read(2*1024*1024+1))
            else:
                body=request.get_json(silent=True)
                if not isinstance(body,dict): return jsonify(error="Invalid request"),400
                store.add_comment(sid,rid,user["id"],body.get("message"))
            return jsonify(ok=True),201
        except store.Missing: return jsonify(error="Row not found"),404
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/rows/<rid>/files/<fid>")
    def download(sid,rid,fid):
        user,error=actor()
        if error: return error
        try:
            name,data=store.get_file(sid,rid,fid)
            return send_file(io.BytesIO(data),as_attachment=True,download_name=name,mimetype="application/octet-stream")
        except store.Missing: return jsonify(error="File not found"),404
    app.register_blueprint(bp)
