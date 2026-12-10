"""Native collaboration endpoints. Redis stores only expiring presence;
PostgreSQL watermarks and the board cursor recover missed updates."""
import json
import math
import os
import re
import time
from threading import BoundedSemaphore
from flask import Response,g,jsonify,request,session
from redis.exceptions import RedisError

UUID=re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
RANK={"editing":4,"dragging":3,"viewing":2,"idle":1}


def scope_for(scope=None,field=""):
    scope=str(scope or ("dashboard" if str(field).startswith("dashboard:") else "live_board"))
    if scope not in ("dashboard","live_board"):raise ValueError("Invalid presence workspace.")
    return scope


def snapshot(presence,actor,scope):
    empty=dict(workspace=scope,online=0,editing=0,peers=[],members=[],degraded=True)
    if presence is None:return empty
    try:rows=presence.rows(scope)
    except RedisError:return empty
    activity=actor["role"] in ("developer","super_admin") and scope=="live_board"
    unique={}
    for row in rows:
        action=row.get("action")
        if action not in RANK:continue
        uid=int(row["user_id"])
        rank=RANK[action] if activity else 1
        timestamp=float(row["updated_at"])
        previous=unique.get(uid)
        if previous and (rank,timestamp)<=(previous[0],previous[1]):continue
        item=dict(user_id=uid,name=row["user_name"],action=action if activity else "idle",
                  case_id=row.get("case_id","") if activity else "",field=row.get("field","") if activity else "",
                  draft=row.get("draft","") if activity else "",updated_at=timestamp)
        unique[uid]=(rank,timestamp,item)
    members=[entry[2] for entry in sorted(unique.values(),key=lambda item:(-item[0],item[2]["name"].casefold(),item[2]["user_id"]))]
    return dict(workspace=scope,online=len(members),editing=sum(m["action"]=="editing" for m in members),
                peers=[m for m in members if m["user_id"]!=int(actor["id"])],members=members)


def register(app,services,presence=None):
    slots=BoundedSemaphore(32)
    from api.routes.native_websocket import register as register_socket
    register_socket(app,services,presence,slots)

    @app.get("/api/workspace/version")
    def api_native_workspace_version():
        return jsonify(ok=True,build_id=(os.getenv("RAILWAY_GIT_COMMIT_SHA") or "native-rehearsal")[:12])

    @app.route("/api/workspace/presence",methods=["GET","POST"])
    def api_native_workspace_presence():
        actor=g.native_actor
        try:
            if request.method=="GET":
                return jsonify(snapshot(presence,actor,scope_for(request.args.get("workspace"))))
            data=request.get_json(silent=True)
            if not isinstance(data,dict):raise ValueError("Invalid collaboration session.")
            ident=data.get("session_id")
            action=data.get("action","idle")
            field=str(data.get("field") or "")
            case=str(data.get("case_id") or "")
            if not isinstance(ident,str) or not UUID.fullmatch(ident) or action not in (*RANK,"left"):
                raise ValueError("Invalid collaboration session.")
            scope=scope_for(data.get("workspace"),field)
            if scope=="dashboard":
                action="left" if action=="left" else "idle"
                field="dashboard:"+field.removeprefix("dashboard:")[:48]
                case=""
            elif field.startswith("dashboard:") or len(field)>60 or len(case)>100:
                raise ValueError("Invalid collaboration context.")
            if presence is None:return jsonify(snapshot(None,actor,scope)),503
            if action=="left":
                presence.remove(ident,actor["id"])
            elif not presence.heartbeat(ident,dict(user_id=str(actor["id"]),user_name=str(actor.get("name") or "Team member")[:70],
                   action=action,case_id=case,field=field,workspace=scope,
                   draft=str(data.get("draft") or "")[:180] if scope=="live_board" else "")):
                return jsonify(error="Presence session unavailable."),409
            presence.bump()
            return jsonify(snapshot(presence,actor,scope))
        except ValueError as exc:return jsonify(error=str(exc)),400
        except RedisError:return jsonify(snapshot(None,actor,scope)),503

    @app.get("/api/workspace/stream")
    def api_native_workspace_stream():
        actor=g.native_actor
        uid=actor["id"]
        token=session.get("web_session_id")
        mobile_digest=getattr(g,"mobile_token_hash",None)
        try:
            duration=float(request.args.get("max_seconds",75))
            if not math.isfinite(duration):raise ValueError()
            duration=max(1,min(duration,110))
        except (ValueError,TypeError):duration=75
        if not slots.acquire(blocking=False):return jsonify(error="Realtime capacity reached. Retry with polling."),503
        def authorized():
            if mobile_digest:
                if services.tokens.mobile_uid(mobile_digest)!=uid:return None
            elif not services.security.active_session(uid,token):return None
            user=services.roster.get_user(uid)
            if not user:return None
            role=user["role"]
            if role in ("manager","admin"):role="super_admin"
            if role not in ("agent","super_admin","developer"):return None
            if role!="developer" and "cases" not in services.permissions.load().get(role,[]):return None
            return {**user,"id":uid,"role":role}
        def event(name,data):
            return "event: "+name+"\ndata: "+json.dumps(data,ensure_ascii=False)+"\n\n"
        def stream():
            try:
                current=authorized()
                if current is None:return
                watermark=services.cases.board_watermark(uid,current["role"])
                peers=snapshot(presence,current,"live_board")
                yield "retry: 1500\n\n"
                yield event("ready",{**watermark,"presence":peers})
                start=last_ping=time.monotonic()
                while time.monotonic()-start<duration:
                    time.sleep(1)
                    # Never trust Redis delivery or an old session role.
                    current=authorized()
                    if current is None:return
                    next_watermark=services.cases.board_watermark(uid,current["role"])
                    if next_watermark!=watermark:
                        watermark=next_watermark
                        yield event("changed",{**watermark,"events":[]})
                    updated=snapshot(presence,current,"live_board")
                    if updated!=peers:
                        peers=updated
                        yield event("presence",{"presence":peers})
                    if time.monotonic()-last_ping>=18:
                        last_ping=time.monotonic()
                        yield event("ping",{"ts":int(time.time())})
            finally:
                pass
        response=Response(stream(),mimetype="text/event-stream",headers={"Cache-Control":"no-store","X-Accel-Buffering":"no"})
        response.call_on_close(slots.release)
        return response
