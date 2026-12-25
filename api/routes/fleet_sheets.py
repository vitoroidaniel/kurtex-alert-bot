"""Authenticated Sheets API; uses existing role and CSRF checks."""
import csv
import io
import zipfile
from datetime import date, datetime
from flask import Blueprint, jsonify, request, send_file
from backend.storage import fleet_sheets_store as store

def register(app, actor):
    bp=Blueprint("fleet_sheets",__name__)

    def _is_developer(user):
        from backend.storage.user_store import get_user
        uid = str(user["id"])
        profile = get_user(int(uid)) if uid.isdecimal() else None
        return bool(profile and profile.get("role") == "developer")

    @bp.before_request
    def _sheets_workspace_gate():
        # One policy for every Sheets endpoint, including direct API calls.
        if request.method == "OPTIONS":
            return None
        user, error = actor(write=request.method not in ("GET", "HEAD"))
        if error:
            return error
        if not (_is_developer(user) or store.workspace_access_granted(user["id"])):
            return jsonify(error="Sheets access is restricted"), 403
        return None

    @bp.route("/api/fleet-sheets/access", methods=["GET", "PUT"])
    def workspace_access():
        user, error = actor(write=request.method == "PUT")
        if error:
            return error
        developer = _is_developer(user)
        if request.method == "GET":
            if not developer:
                return jsonify(can_manage=False, allowed=True)
            from backend.storage.user_store import get_all_user_dicts
            profiles = [{"id":str(p["id"]), "name":p.get("name") or p.get("username") or str(p["id"]),
                         "username":str(p.get("username") or "").lstrip("@"),
                         "role":p.get("role") or "agent", "allowed":store.workspace_access_granted(p["id"])}
                        for p in get_all_user_dicts()]
            return jsonify(can_manage=True, allowed=True, users=profiles)
        if not developer:
            return jsonify(error="Developer permission required"), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or type(body.get("allowed")) is not bool:
            return jsonify(error="Invalid permission update"), 400
        uid = str(body.get("user_id") or "").strip()
        from backend.storage.user_store import get_user
        if not uid.isdecimal() or not get_user(int(uid)):
            return jsonify(error="Unknown user"), 404
        if get_user(int(uid)).get("role") == "developer":
            return jsonify(error="Developer access cannot be revoked"), 400
        store.set_workspace_access(uid, body["allowed"], user["id"])
        return jsonify(ok=True, user_id=uid, allowed=body["allowed"])

    def _require_access(sid,user,need="read"):
        lvl=store.effective_access(sid,user["id"],user["manager"])
        if lvl=="none": raise PermissionError("You do not have access to this sheet")
        if need=="write" and lvl=="read": raise PermissionError("You have read-only access to this sheet")
        if need=="full" and lvl in ("read","limited"): raise PermissionError("Your access level does not allow this action")
        return lvl

    def _with_creator_names(records, user):
        # Only resolve identities for records already authorized by the store.
        ids={str(row.get(key) or "") for row in records for key in ("created_by","owner_id")}
        profiles={}
        if ids - {""}:
            try:
                from backend.storage.user_store import get_all_user_dicts
                profiles={str(u["id"]):u for u in get_all_user_dicts() if str(u["id"]) in ids}
            except Exception:
                app.logger.warning("Fleet Sheets creator directory unavailable")
        result=[]
        for row in records:
            uid=str(row.get("created_by") or "")
            profile=profiles.get(uid,{})
            name=profile.get("name") or (user.get("name") if uid==str(user["id"]) else "")
            username=profile.get("username") or ""
            owner=str(row.get("owner_id") or uid)
            owner_profile=profiles.get(owner,{})
            owner_name=owner_profile.get("name") or (user.get("name") if owner==str(user["id"]) else "")
            result.append({**row,"created_by_name":name or "","created_by_username":username,
                           "owner_name":owner_name or "","owner_username":owner_profile.get("username") or ""})
        return result

    @bp.route("/api/fleet-sheets",methods=["GET","POST"])
    def collection():
        user,error=actor(write=request.method=="POST")
        if error: return error
        if request.method=="GET":
            return jsonify(sheets=_with_creator_names(store.list_sheets(user["id"],user["manager"]),user),can_manage=user["manager"])
        body=request.get_json(silent=True)
        if not isinstance(body,dict): return jsonify(error="Invalid request"),400
        try: return jsonify(id=store.create(body.get("name"),user["id"],body.get("folder_id") or None,user["manager"])),201
        except store.Missing: return jsonify(error="Folder not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
        except (ValueError,TypeError) as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/folders",methods=["GET","POST"])
    def folders():
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            if request.method=="GET":
                return jsonify(folders=_with_creator_names(store.list_folders(user["id"],user["manager"]),user))
            body=request.get_json(silent=True)
            if not isinstance(body,dict): raise ValueError("Invalid request")
            return jsonify(folder=store.create_folder(body.get("name"),user["id"],body.get("access"))),201
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/folders/<fid>/sheets",methods=["GET"])
    def folder_sheets(fid):
        user,error=actor(write=False)
        if error: return error
        try:
            data=store.folder_contents(fid,user["id"],user["manager"])
            records=_with_creator_names([data["folder"],*data["sheets"]],user)
            return jsonify(folder=records[0],sheets=records[1:])
        except store.Missing: return jsonify(error="Folder not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/folders/<fid>",methods=["GET","PATCH","DELETE"])
    def folder_item(fid):
        user,error=actor(write=request.method!="GET")
        if error: return error
        try:
            if request.method=="GET":
                f=next((f for f in store.list_folders(user["id"],user["manager"]) if f["id"]==fid),None)
                if f is None: raise store.Missing()
                result={"folder":_with_creator_names([f],user)[0]}
                if f["access_level"]=="manage":
                    from backend.storage.user_store import get_all_user_dicts
                    result["users"]=[{"id":str(u["id"]),"name":u.get("name") or "User "+str(u["id"]),"username":u.get("username") or "","role":u.get("role") or "agent"} for u in get_all_user_dicts()]
                return jsonify(result)
            if request.method=="DELETE":
                store.delete_folder(fid,user["id"],user["manager"])
                return jsonify(ok=True)
            body=request.get_json(silent=True)
            if not isinstance(body,dict): raise ValueError("Invalid request")
            return jsonify(folder=store.update_folder(fid,body,user["id"],user["manager"]))
        except store.Missing: return jsonify(error="Folder not found"),404
        except store.Conflict: return jsonify(error="Folder changed. Reload and retry."),409
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/folders/<rid>/ownership",methods=["GET","PUT"])
    @bp.route("/api/fleet-sheets/<rid>/ownership",methods=["GET","PUT"])
    def ownership(rid):
        user,error=actor(write=request.method=="PUT")
        if error: return error
        kind="folder" if request.path.startswith("/api/fleet-sheets/folders/") else "sheet"
        try:
            from backend.storage.user_store import get_all_user_dicts
            profiles=[{"id":str(p["id"]),"name":p.get("name") or "", "username":p.get("username") or "", "role":p.get("role") or ""}
                      for p in get_all_user_dicts() if p.get("role") in ("agent","developer","super_admin","manager","admin")]
            if request.method=="GET":
                return jsonify(store.ownership_options(kind,rid,user["id"],user["manager"],profiles))
            body=request.get_json(silent=True)
            if not isinstance(body,dict): raise ValueError("Invalid request")
            target=next((p for p in profiles if p["id"]==str(body.get("owner_id") or "")),None)
            if target is None: raise ValueError("Select a valid workspace user")
            return jsonify(store.transfer_ownership(kind,rid,user["id"],user["manager"],target,body.get("revision"),user.get("name","")))
        except store.Missing: return jsonify(error="Folder or sheet not found"),404
        except store.Conflict: return jsonify(error="Ownership or resource changed. Reopen and retry."),409
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/folder",methods=["PUT"])
    def sheet_folder(sid):
        user,error=actor(write=True,manager=True)
        if error: return error
        try:
            body=request.get_json(silent=True)
            if not isinstance(body,dict) or "folder_id" not in body: raise ValueError("Select a destination")
            fid=body["folder_id"]
            if fid is not None and (not isinstance(fid,str) or not fid): raise ValueError("Invalid folder")
            return jsonify(sheet=store.move_sheet(sid,fid,user["id"],user["manager"]))
        except store.Missing: return jsonify(error="Sheet or folder not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/import-workbook",methods=["POST"])
    def import_workbook():
        user,error=actor(write=True)
        if error: return error
        try:
            import json
            from openpyxl import load_workbook
            from openpyxl.utils.exceptions import InvalidFileException
            from xml.etree.ElementTree import ParseError
            target=request.form.get("target") or None
            if target: _require_access(target,user,"full")
            upload=request.files.get("file")
            if upload is None: raise ValueError("Select an Excel or CSV file")
            data=upload.stream.read(4*1024*1024+1)
            if len(data)>4*1024*1024: raise ValueError("File limit is 4 MiB")
            filename=str(upload.filename or "Imported sheet")
            def clean_grid(name, records):
                rows=[]
                for row in records:
                    row=list(row)
                    while row and (row[-1] is None or row[-1]==""): row.pop()
                    if not row: continue
                    if len(row)>100: raise ValueError("Worksheet '"+name+"': maximum 100 columns")
                    vals=[None if v is None or v=="" else v.date().isoformat() if isinstance(v,datetime) and v.time()==datetime.min.time() else str(v) for v in row]
                    if any(v is not None and len(v)>10000 for v in vals): raise ValueError("Worksheet '"+name+"': a cell exceeds 10,000 characters")
                    rows.append(vals)
                    if len(rows)>10001: raise ValueError("Worksheet '"+name+"': maximum 10,000 data rows")
                if not rows: return None
                width=max(map(len,rows))
                heads=[str(v or ("Column "+str(i+1))) for i,v in enumerate(rows[0]+[None]*(width-len(rows[0])))]
                headers=[];used=set()
                for h in heads:
                    base=h.strip()[:90] or "Column";h=base;n=2
                    while h.casefold() in used:
                        h=base+" ("+str(n)+")";n+=1
                    used.add(h.casefold());headers.append(h)
                return (name[:100],headers,[r+[None]*(width-len(r)) for r in rows[1:]])
            if filename.lower().endswith(".csv"):
                name=filename.rsplit(".",1)[0] or "Imported CSV"
                if data.startswith((b"\xff\xfe",b"\xfe\xff")): decoded=data.decode("utf-16")
                else:
                    try: decoded=data.decode("utf-8-sig")
                    except UnicodeDecodeError: decoded=data.decode("cp1252")
                try: dialect=csv.Sniffer().sniff(decoded[:65536],delimiters=",;\t")
                except csv.Error:
                    first=next((l for l in decoded.splitlines() if l.strip()),"")
                    delimiter=max((",", ";", "\t"),key=first.count)
                    dialect=None
                reader=csv.reader(io.StringIO(decoded),dialect,strict=True) if dialect else csv.reader(io.StringIO(decoded),delimiter=delimiter,strict=True)
                grids=[clean_grid(name,reader)]
            elif filename.lower().endswith(".xlsx"):
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    if len(archive.infolist())>1000 or sum(x.file_size for x in archive.infolist())>32*1024*1024: raise ValueError("Workbook is too large after decompression")
                wb=load_workbook(io.BytesIO(data),read_only=True,data_only=False,keep_links=False)
                try:
                    if len(wb.worksheets)>20: raise ValueError("Maximum 20 worksheets")
                    grids=[]
                    for ws in wb.worksheets:
                        ws.reset_dimensions()
                        grids.append(clean_grid(ws.title,ws.iter_rows(values_only=True)))
                finally: wb.close()
            else: raise ValueError("Use .xlsx or .csv; save older .xls files as .xlsx")
            grids=[g for g in grids if g is not None]
            if not grids: raise ValueError("No non-empty worksheets found")
            if sum(len(g[1])*len(g[2]) for g in grids)>200000: raise ValueError("Maximum 200,000 cells per workbook")
            if request.form.get("preview")=="1":
                return jsonify(worksheets=[{"index":i,"name":g[0],"columns":len(g[1]),"rows":len(g[2]),"headers":g[1],"sample":g[2][:3]} for i,g in enumerate(grids)])
            selection=json.loads(request.form.get("selection","[]"))
            if not isinstance(selection,list) or not selection or any(type(i) is not int or not 0<=i<len(grids) for i in selection): raise ValueError("Select worksheets")
            if target:
                if len(selection)!=1: raise ValueError("Select one worksheet when importing into an existing sheet")
                mapping=json.loads(request.form.get("mapping","null"))
                return jsonify(sheets=store.import_into_sheet(target,grids[selection[0]],user["id"],user["manager"],request.form.get("token"),user.get("name",""),mapping)),201
            return jsonify(sheets=store.import_new_sheets([grids[i] for i in dict.fromkeys(selection)],user["id"],request.form.get("token"),request.form.get("folder_id") or None,user["manager"])),201
        except store.Missing: return jsonify(error="Sheet not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
        except (zipfile.BadZipFile,InvalidFileException,ParseError,KeyError):
            return jsonify(error="Invalid Excel file. Open it in Excel and save a new .xlsx copy."),400
        except (ValueError,UnicodeError,csv.Error,TypeError,OverflowError) as e: return jsonify(error=str(e)),400
    @bp.route("/api/fleet-sheets/<sid>",methods=["GET","PATCH"])
    def item(sid):
        user,error=actor(write=request.method=="PATCH")
        if error: return error
        try:
            if request.method=="GET":
                lvl=_require_access(sid,user,"read")
                offset=max(0,request.args.get("offset",0,type=int))
                limit=max(1,min(200,request.args.get("limit",100,type=int)))
                payload=store.detail(sid,offset,limit,request.args.get('q',''),request.args.get('sort',''),request.args.get('direction','asc'),request.args.get('filter_col',''))
                payload["access_level"]=lvl
                payload["sheet"]=_with_creator_names([payload["sheet"]],user)[0]
                if user["manager"]:
                    payload["access"]=store.get_access(sid)["access"]
                return jsonify(**payload)
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            op=body.get("op","")
            need="full" if op in ("row","add_rows","insert_row","move_row","restore_rows","paste","import","rename","column","format","settings","reorder_column","resize_column","column_properties","delete_column","archive") else "write"
            _require_access(sid,user,need)
            return jsonify(store.mutate(sid,body,user["id"],user["manager"],user.get("name","")))
        except store.Missing: return jsonify(error="Sheet or row not found"),404
        except store.Conflict: return jsonify(error="Changed by another agent. Reload and retry."),409
        except PermissionError as e: return jsonify(error=str(e)),403
        except (ValueError,OverflowError) as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/access",methods=["GET","PUT"])
    def sheet_access(sid):
        user,error=actor(write=request.method=="PUT",manager=request.method=="PUT")
        if error: return error
        try:
            if request.method=="GET":
                lvl=_require_access(sid,user,"read")
                out={"access_level":lvl,"can_manage_access":user["manager"]}
                if user["manager"]:
                    out["access"]=store.get_access(sid)["access"]
                    try:
                        from backend.storage.user_store import get_all_user_dicts
                        out["users"]=[
                            {"id":str(u["id"]),"name":u.get("name") or f"User {u['id']}","username":u.get("username") or "","role":u.get("role") or "agent"}
                            for u in sorted(get_all_user_dicts(),key=lambda x:((x.get("name") or "").lower(),str(x.get("id"))))
                        ]
                    except Exception:
                        out["users"]=[]
                return jsonify(**out)
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            acc=store.save_access(sid,body,user["id"],user.get("name",""))
            return jsonify(ok=True,access=acc)
        except store.Missing: return jsonify(error="Sheet not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400
    @bp.route("/api/fleet-sheets/<sid>/events")
    @bp.route("/api/fleet-sheets/<sid>/summary")
    @bp.route("/api/fleet-sheets/<sid>/export")
    def extra(sid):
        user,error=actor()
        if error: return error
        try:
            _require_access(sid,user,"read")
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
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/sync")
    def sync(sid):
        user,error=actor()
        if error: return error
        try:
            _require_access(sid,user,"read")
            return jsonify(cursor=store.sync_cursor(sid))
        except store.Missing: return jsonify(error="Sheet not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/presence",methods=["POST"])
    def presence(sid):
        user,error=actor(write=True)
        if error: return error
        try:
            _require_access(sid,user,"read")
            return jsonify(people=store.heartbeat(sid,user["id"],user.get("name",user["id"])))
        except store.Missing: return jsonify(error="Sheet not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/notes",methods=["GET","POST"])
    def notes(sid):
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            _require_access(sid,user,"write" if request.method=="POST" else "read")
            if request.method=="GET": return jsonify(notes=store.sheet_notes(sid))
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            store.add_sheet_note(sid,user["id"],body.get("message"),user.get("name",""))
            return jsonify(ok=True),201
        except store.Missing: return jsonify(error="Sheet not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/notes/<nid>",methods=["DELETE"])
    def delete_note(sid,nid):
        user,error=actor(write=True)
        if error: return error
        try:
            _require_access(sid,user,"write")
            store.delete_sheet_note(sid,nid,user["id"],user["manager"],user.get("name",""))
            return jsonify(ok=True)
        except store.Missing: return jsonify(error="Note not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/conversations",methods=["GET"])
    def conversations(sid):
        user,error=actor()
        if error: return error
        try:
            _require_access(sid,user,"read")
            return jsonify(**store.all_conversations(sid))
        except store.Missing: return jsonify(error="Sheet not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/comments/<cid>",methods=["DELETE"])
    def delete_comment_route(sid,cid):
        user,error=actor(write=True)
        if error: return error
        try:
            _require_access(sid,user,"write")
            store.delete_comment(sid,cid,user["id"],user["manager"],user.get("name",""))
            return jsonify(ok=True)
        except store.Missing: return jsonify(error="Comment not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403

    @bp.route("/api/fleet-sheets/<sid>/files",methods=["GET","POST"])
    def sheet_files(sid):
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            _require_access(sid,user,"write" if request.method=="POST" else "read")
            if request.method=="GET":
                kind=request.args.get("kind") or None
                return jsonify(**store.all_files(sid,kind))
            file=request.files.get("file")
            if file is None: raise ValueError("Select a file")
            fid=store.add_sheet_file(sid,user["id"],file.filename,file.stream.read(2*1024*1024+1),request.form.get("kind","attachment"),user.get("name",""))
            return jsonify(ok=True,id=fid),201
        except store.Missing: return jsonify(error="Sheet not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/files/<fid>",methods=["GET","DELETE"])
    def sheet_file_item(sid,fid):
        user,error=actor(write=request.method=="DELETE")
        if error: return error
        try:
            _require_access(sid,user,"write" if request.method=="DELETE" else "read")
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
            _require_access(sid,user,"full")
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
        except PermissionError as e: return jsonify(error=str(e)),403
        except (ValueError,TypeError,OverflowError,zipfile.BadZipFile,KeyError): return jsonify(error="Invalid workbook or row data. Check headers and field types."),400

    @bp.route("/api/fleet-sheets/<sid>/rows/<rid>",methods=["GET","POST"])
    def row_detail(sid,rid):
        user,error=actor(write=request.method=="POST")
        if error: return error
        try:
            _require_access(sid,user,"write" if request.method=="POST" else "read")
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
        except PermissionError as e: return jsonify(error=str(e)),403
        except ValueError as e: return jsonify(error=str(e)),400

    @bp.route("/api/fleet-sheets/<sid>/rows/<rid>/files/<fid>",methods=["GET","DELETE"])
    def download(sid,rid,fid):
        user,error=actor(write=request.method=="DELETE")
        if error: return error
        try:
            _require_access(sid,user,"write" if request.method=="DELETE" else "read")
            if request.method=="DELETE":
                store.delete_file(sid,fid,user["id"],user["manager"],rid,user.get("name",""))
                return jsonify(ok=True)
            name,data=store.get_file(sid,rid,fid)
            return send_file(io.BytesIO(data),as_attachment=True,download_name=name,mimetype="application/octet-stream")
        except store.Missing: return jsonify(error="File not found"),404
        except PermissionError as e: return jsonify(error=str(e)),403
    app.register_blueprint(bp)
