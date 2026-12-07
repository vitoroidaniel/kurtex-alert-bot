"""Authenticated Sheets API; uses existing role and CSRF checks."""
from flask import Blueprint, jsonify, request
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
                return jsonify(**store.detail(sid,offset,limit))
            body=request.get_json(silent=True)
            if not isinstance(body,dict): return jsonify(error="Invalid request"),400
            return jsonify(store.mutate(sid,body,user["id"],user["manager"]))
        except store.Missing: return jsonify(error="Sheet or row not found"),404
        except store.Conflict: return jsonify(error="Changed by another agent. Reload and retry."),409
        except PermissionError as e: return jsonify(error=str(e)),403
        except (ValueError,OverflowError) as e: return jsonify(error=str(e)),400
    app.register_blueprint(bp)
