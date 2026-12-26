"""Native developer diagnostics and signed recycle restore preview."""
import hashlib
import time
from flask import g,jsonify,request,session
from itsdangerous import URLSafeTimedSerializer,BadData
from backend.infrastructure.postgres_recovery import Recovery

def register(app,services):
    recovery=Recovery(services.workspace)
    @app.get("/api/developer/operations")
    def api_native_developer_operations():
        if g.native_actor["role"]!="developer":return jsonify(error="Developer access required."),403
        return jsonify(database=recovery.diagnostics(),backup={"state":"unverified","reason":"Native backup provider not connected"},
                       application_ready=False,storage_engine="postgresql")
    @app.post("/api/developer/database")
    def api_native_developer_database():
        actor=g.native_actor
        if actor["role"]!="developer" or getattr(g,"mobile_authenticated",False):return jsonify(error="Developer browser access required."),403
        data=request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify(error="Invalid request."),400
        cmd=data.get("command");cid=data.get("case_id","")
        if not isinstance(cid,str) or len(cid)>160:return jsonify(error="Invalid case ID."),400
        signer=URLSafeTimedSerializer(app.secret_key,salt="native-recycle-v1")
        try:
            if cmd in ("db stats","db integrity"):result=recovery.diagnostics(cmd=="db integrity")
            elif cmd=="recycle list":result={"records":recovery.list_deleted()}
            elif cmd=="expense history":result={"records":recovery.audit(cid or None)}
            elif cmd=="case history":
                case=services.cases.get(cid)
                if not case:raise LookupError("Case not found.")
                result={"history":(case.get("workspace_history") or [])[-100:],"financial":recovery.audit(cid)}
            elif cmd=="security history":result={"records":services.audit.recent()}
            elif cmd=="storage health":result={"engine":"postgresql","database":recovery.diagnostics(),"external_media_verified":False}
            elif cmd in ("backup status","backup list","logs backup"):result={"state":"unverified","points":[],"events":[],"reason":"Native backup provider not connected"}
            elif cmd=="restore preview":
                if data.get("prefix")!="recycle-bin" or data.get("group")!="deleted_case":return jsonify(error="Only verified native recycle archives are supported."),503
                result=recovery.preview(actor,cid)
                result["token"]=signer.dumps({k:result[k] for k in ("archive_id","checksum","child_checksum")}|{"cid":cid,"uid":actor["id"]})
            elif cmd=="restore apply":
                token=session.get("web_session_id","")
                elevated=(services.security.enabled(actor["id"]) and session.get("security_verified_session")==hashlib.sha256(token.encode()).hexdigest()
                          and session.get("security_verified_until",0)>time.time())
                if not elevated:return jsonify(error="Verify your authenticator before restoring."),403
                if data.get("confirm") is not True:raise ValueError("Explicit restore confirmation required.")
                try:claim=signer.loads(data.get("token",""),max_age=600)
                except (BadData,TypeError):raise ValueError("Preview expired.")
                if claim.get("uid")!=actor["id"]:raise PermissionError("Preview belongs to another developer.")
                result=recovery.restore(actor,claim["cid"],claim["archive_id"],claim["checksum"],claim["child_checksum"])
            elif cmd in ("backup now","backup verify","expense diagnostics"):return jsonify(error="Operation not connected in native validation."),503
            else:return jsonify(error="Unsupported operation."),400
            return jsonify(result)
        except LookupError as exc:return jsonify(error=str(exc)),404
        except PermissionError as exc:return jsonify(error=str(exc)),403
        except ValueError as exc:return jsonify(error=str(exc)),400
