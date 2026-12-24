"""Developer security, recovery and monitoring routes.

Dependencies are injected explicitly; never import api.server from this module.
"""
import json
import time
from flask import g, jsonify, request, session
from backend.storage import db as kurtex_db, web_security


def register(app, DATA_DIR, logger, csrf_check):
    _feedback_csrf_error = csrf_check
    @app.route("/api/developer/security", methods=["POST"])
    def api_developer_security():
        from backend.storage import security_events
        from backend.web_account_codes import consume_code
        actor=session.get("user") or {}
        uid=actor.get("id")
        if not uid:
            return jsonify(error="Sign in required."),401
        with kurtex_db.read_conn(DATA_DIR) as conn:
            row=conn.execute("SELECT role FROM users WHERE id=?",(uid,)).fetchone()
        if not row or row["role"]!="developer":
            return jsonify(error="Developer permission required."),403
        csrf=_feedback_csrf_error()
        if csrf:
            return csrf
        data=request.get_json(silent=True)
        if not isinstance(data,dict):
            return jsonify(error="Invalid request."),400
        token=session.get("web_session_id")
        registered=web_security.registered(DATA_DIR,uid,token)
        configured=web_security.enabled(DATA_DIR,uid)
        command=data.get("command")
        if command=="status":
            return jsonify(registered=registered,totp_enabled=configured,
                           elevated=registered and session.get("security_verified_until",0)>time.time(),
                           sessions=web_security.list_sessions(DATA_DIR,uid,token),
                           events=security_events.recent(DATA_DIR))
        if not registered:
            return jsonify(error="Sign out and sign in again to register this browser."),403
        if command=="enroll":
            if configured:
                return jsonify(error="Authenticator already enabled."),409
            if not web_security.attempt(DATA_DIR,"enroll:"+str(uid),limit=5):
                return jsonify(error="Too many attempts. Retry in five minutes."),429
            if consume_code(DATA_DIR,data.get("telegram_code",""),int(uid))!=int(uid):
                security_events.record(DATA_DIR,uid,"authenticator enrollment","denied")
                return jsonify(error="Use a fresh Kurtex Telegram sign-in code."),403
            seed=web_security.enrollment(DATA_DIR,uid,app.secret_key)
            from backend.storage.authenticator_qr import enrollment_qr
            response = jsonify(secret=seed,qr_png=enrollment_qr(seed,uid),expires_in=600)
            response.headers["Cache-Control"]="no-store"
            return response
        if command in ("confirm enrollment","verify"):
            if not web_security.verify(DATA_DIR,uid,app.secret_key,data.get("code"),enroll=command=="confirm enrollment"):
                security_events.record(DATA_DIR,uid,"authenticator verification","denied")
                return jsonify(error="Invalid, expired or previously used code. Try a new code."),403
            session["security_verified_until"]=int(time.time())+web_security.STEP_TTL
            security_events.record(DATA_DIR,uid,"authenticator verification","success")
            return jsonify(ok=True)
        if command=="revoke":
            if not configured or session.get("security_verified_until",0)<=time.time():
                return jsonify(error="Enable and verify your authenticator first."),403
            target=data.get("session_id")
            if target==web_security.digest(token):
                return jsonify(error="Use Sign out to end your current session."),400
            if not web_security.revoke(DATA_DIR,uid,target):
                return jsonify(error="Session not found."),404
            security_events.record(DATA_DIR,uid,"session revoke","success")
            return jsonify(ok=True)
        if command=="people sessions":
            with kurtex_db.read_conn(DATA_DIR) as conn:
                people=[dict(row,sessions=[]) for row in conn.execute("SELECT id,name,username,role FROM users ORDER BY name COLLATE NOCASE")]
            by_id={str(person["id"]):person for person in people}
            mine=web_security.family(DATA_DIR,web_security.digest(token))
            for item in web_security.list_all_sessions(DATA_DIR):
                owner=str(item.pop("uid"))
                if owner not in by_id:
                    by_id[owner]={"id":owner,"name":"","username":"","role":"removed","sessions":[]}
                    people.append(by_id[owner])
                by_id[owner]["sessions"].append(dict(item,current=item["id"] in mine))
            return jsonify(can_end_unused=True,people=[dict(person,id=str(person["id"]),me=str(person["id"])==str(uid)) for person in people])
        if command=="end person sessions":
            if not configured or session.get("security_verified_until",0)<=time.time():
                return jsonify(error="Enable and verify your authenticator first."),403
            person,target=str(data.get("user_id") or ""),data.get("session_id")
            if not person.isascii() or not person.isdigit() or len(person)>20:
                return jsonify(error="Invalid person."),400
            mine=web_security.family(DATA_DIR,web_security.digest(token))
            idle=data.get("idle_days")
            if idle is not None:
                if type(idle) is not int or not 1<=idle<=30:
                    return jsonify(error="Choose between 1 and 30 days."),400
                ended=web_security.revoke_idle(DATA_DIR,person,idle,keep=mine)
            elif target is not None:
                if target in mine:
                    return jsonify(error="Use Sign out to end your current session."),400
                if not web_security.revoke(DATA_DIR,person,target):
                    return jsonify(error="That session has already ended."),404
                ended=1
            else:
                from backend import web_remember_grants
                ended=web_security.revoke_user(DATA_DIR,person,keep=mine)
                web_remember_grants.revoke_user(DATA_DIR,person)
            security_events.record(DATA_DIR,uid,"session revoke","success",person)
            return jsonify(ok=True,ended=ended)
        return jsonify(error="Unsupported operation."),400

    @app.route("/api/developer/database", methods=["POST"])
    def api_developer_database():
        from backend.storage import backup_ops as ops, security_events
        from itsdangerous import URLSafeTimedSerializer, BadData
        actor = session.get("user") or {}
        if not actor.get("id"):
            return jsonify(error="Sign in required."), 401
        with kurtex_db.read_conn(DATA_DIR) as conn:
            live_user = conn.execute("SELECT role,name FROM users WHERE id=?", (str(actor["id"]),)).fetchone()
        if not live_user or live_user["role"] != "developer":
            security_events.record(ops.DATA,actor["id"],"access denied","denied")
            return jsonify(error="Developer permission required."), 403
        stored = dict(live_user)
        csrf = _feedback_csrf_error()
        if csrf:
            security_events.record(ops.DATA,actor["id"],"csrf rejected","denied")
            return csrf
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Invalid request."), 400
        cmd = data.get("command")
        cid = data.get("case_id", "")
        prefix = data.get("prefix", "")
        group = data.get("group", "expenses")
        if not isinstance(cid, str) or len(cid) > 128 or not isinstance(group, str) or group not in ops.FIELDS:
            return jsonify(error="Invalid case or field group."), 400
        signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-recovery-v1")
        try:
            if cmd == "security history":
                result = {"records": security_events.recent(ops.DATA)}
            elif cmd == "storage health":
                result = security_events.storage_health(ops.DATA)
            elif cmd == "recycle list":
                from backend.storage import recycle_bin
                result = {"records": recycle_bin.list_deleted(ops.DATA)}
            elif cmd == "backup status":
                result = ops.status()
            elif cmd == "logs backup":
                result = {"events": ops.status().get("events", [])}
            elif cmd == "backup list":
                result = {"points": [{**p, "files": len(p["files"]), "size": sum(x["size"] for x in p["files"])} for p in ops.list_points()]}
            elif cmd == "backup now":
                result = {"prefix": ops.run_backup("manual")}
            elif cmd == "backup verify":
                result = ops.verify_point(prefix)
            elif cmd == "db stats":
                result = ops.stats()
            elif cmd == "db integrity":
                result = ops.stats(integrity=True)
            elif cmd == "expense diagnostics":
                result = ops.expense_diagnostics(cid)
            elif cmd == "expense history":
                result = {"records": ops.audit(cid or None)}
            elif cmd == "case history":
                if not cid:
                    raise ValueError("Enter a case ID.")
                result = ops.case_history(cid)
            elif cmd == "restore preview":
                if not cid:
                    raise ValueError("Enter a case ID.")
                result = ops.preview(prefix, cid, group)
                result["token"] = signer.dumps({"actor":str(actor["id"]), "prefix":prefix, "case_id":cid, "group":group,
                                               "revision":result.pop("revision"), "checksum":result.pop("checksum")})
            elif cmd == "restore apply":
                if web_security.enabled(DATA_DIR,actor["id"]) and (not web_security.registered(DATA_DIR,actor["id"],session.get("web_session_id")) or session.get("security_verified_until",0)<=time.time()):
                    return jsonify(error="Verify your authenticator in Security Center before restoring."),403
                if data.get("confirm") is not True:
                    raise ValueError("Explicit restore confirmation is required.")
                try:
                    token = signer.loads(data.get("token",""), max_age=600)
                except (BadData, TypeError):
                    raise ValueError("Preview expired. Preview again.")
                if token.get("actor") != str(actor["id"]):
                    raise ValueError("Preview belongs to another developer.")
                cid = token["case_id"]
                result = ops.apply_restore(token["prefix"],cid,token["group"],token["revision"],token["checksum"],dict(stored,id=actor["id"]))
            else:
                return jsonify(error="Unsupported operation."), 400
            if isinstance(cmd,str):
                security_events.record(ops.DATA,actor["id"],cmd,"success",cid)
            response = jsonify(result)
            response.headers["Cache-Control"] = "no-store"
            return response
        except LookupError as exc:
            if isinstance(cmd,str):
                security_events.record(ops.DATA,actor["id"],cmd,"failure",cid)
            return jsonify(error=str(exc)), 404
        except ValueError as exc:
            if isinstance(cmd,str):
                security_events.record(ops.DATA,actor["id"],cmd,"failure",cid)
            return jsonify(error=str(exc)), 400
        except BlockingIOError:
            if isinstance(cmd,str):
                security_events.record(ops.DATA,actor["id"],cmd,"failure",cid)
            return jsonify(error="A backup is already running. Try again shortly."), 409
        except Exception:
            if isinstance(cmd,str):
                security_events.record(ops.DATA,actor["id"],cmd,"failure",cid)
            logger.exception("Database operations command failed: %s", cmd if isinstance(cmd, str) else "invalid")
            return jsonify(error="Database operation failed. Check backup status and Railway logs."), 503

    @app.before_request
    def _ops_request_started():
        g.ops_started=time.perf_counter()

    @app.after_request
    def _ops_request_finished(response):
        from backend.core import ops_metrics
        started=getattr(g,"ops_started",None)
        if started is not None and request.path.startswith("/api/"):
            ops_metrics.request_sample(request.endpoint,response.status_code,time.perf_counter()-started)
        return response

    @app.get("/health/ready")
    def ops_readiness():
        # Public health endpoint deliberately exposes no case counts, credentials or topology.
        try:
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect((DATA_DIR/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as conn:
                conn.execute("SELECT id FROM cases LIMIT 1").fetchone()
            return jsonify(status="ready")
        except Exception:
            return jsonify(status="unavailable"),503

    @app.get("/api/developer/operations")
    def api_developer_operations():
        actor=session.get("user") or {}
        if not actor.get("id"):
            return jsonify(error="Sign in required."),401
        with kurtex_db.read_conn(DATA_DIR) as conn:
            row=conn.execute("SELECT role FROM users WHERE id=?",(actor["id"],)).fetchone()
        if not row or row["role"]!="developer":
            return jsonify(error="Developer permission required."),403
        from backend.core import ops_metrics
        from backend.storage import backup_ops
        result=ops_metrics.collect(DATA_DIR)
        result["release"]=ops_metrics.release_status(DATA_DIR)
        backup=backup_ops.status()
        result["backup"]={k:backup.get(k) for k in ("state","last_success","reason","restore_drill","offsite_enabled")}
        try:
            heartbeat=json.loads((DATA_DIR/"bot_runtime.json").read_text())
            result["bot"]={"heartbeat_at":heartbeat.get("heartbeat_at"),"polling_running":bool(heartbeat.get("polling_running"))}
        except (OSError,ValueError):
            result["bot"]={"heartbeat_at":None,"polling_running":None}
        return jsonify(result)


