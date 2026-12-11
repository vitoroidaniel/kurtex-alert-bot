"""Developer security commands using native PostgreSQL repositories."""
import time
import hashlib
from flask import g,jsonify,request,session
from backend.storage.authenticator_qr import enrollment_qr
from backend.storage.web_security import STEP_TTL


def register(app,services):
    @app.post("/api/developer/security")
    def api_native_developer_security():
        actor=g.native_actor
        if actor["role"]!="developer" or getattr(g,"mobile_authenticated",False):
            return jsonify(error="Developer browser session required."),403
        uid=actor["id"]
        token=session.get("web_session_id")
        security=services.security
        audit=services.audit
        if not security.active_session(uid,token):return jsonify(error="Session expired."),401
        data=request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify(error="Invalid request."),400
        command=data.get("command")
        configured=security.enabled(uid)
        digest=hashlib.sha256(token.encode()).hexdigest()
        elevated=configured and session.get("security_verified_session")==digest and session.get("security_verified_until",0)>time.time()
        if command=="status":
            return jsonify(registered=True,totp_enabled=configured,elevated=bool(elevated),sessions=security.list_sessions(uid,token),events=audit.recent())
        if command=="enroll":
            if configured:return jsonify(error="Authenticator already enabled."),409
            if not security.attempt("enroll:"+str(uid),limit=5):return jsonify(error="Too many attempts."),429
            if services.tokens.consume_code(data.get("telegram_code",""),uid)!=uid:
                audit.record(uid,"authenticator enrollment","denied")
                return jsonify(error="Use a fresh Kurtex Telegram sign-in code."),403
            try:seed=security.enrollment(uid,app.secret_key)
            except ValueError:return jsonify(error="Authenticator already enabled."),409
            return jsonify(secret=seed,qr_png=enrollment_qr(seed,uid),expires_in=STEP_TTL)
        if command in ("confirm enrollment","verify"):
            if not security.verify(uid,app.secret_key,data.get("code"),enroll=command=="confirm enrollment"):
                audit.record(uid,"authenticator verification","denied")
                return jsonify(error="Invalid, expired or previously used code."),403
            session["security_verified_until"]=int(time.time())+STEP_TTL
            session["security_verified_session"]=digest
            audit.record(uid,"authenticator verification","success")
            return jsonify(ok=True)
        if command=="revoke":
            if not elevated:return jsonify(error="Enable and verify your authenticator first."),403
            target=data.get("session_id")
            if target==digest:return jsonify(error="Use Sign out to end your current session."),400
            if not security.revoke(uid,target):return jsonify(error="Session not found."),404
            audit.record(uid,"session revoke","success")
            return jsonify(ok=True)
        return jsonify(error="Unsupported operation."),400
