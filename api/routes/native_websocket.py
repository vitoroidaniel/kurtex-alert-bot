"""Native WebSocket transport with one-use Redis tickets and PG recovery.

The server owns identity and case state. No business record lives in Redis.
Validation-only socket enablement; no production activation implied.
"""
import json
import os
import time
import uuid
from urllib.parse import urlsplit
from flask import g,jsonify,request,session
from flask_sock import Sock
from simple_websocket import ConnectionClosed
from redis.exceptions import RedisError
from api.routes.native_realtime import snapshot,RANK


def valid_origin(origin,allowed):
    if not isinstance(origin,str) or len(origin)>300 or origin not in allowed:return False
    try:
        p=urlsplit(origin)
        return bool(p.hostname and not p.username and not p.password and not p.path and not p.query and not p.fragment
                    and (p.scheme=="https" or p.scheme=="http" and p.hostname in ("localhost","127.0.0.1")))
    except ValueError:return False


def authorize(services,claim):
    uid=claim["uid"]
    if claim.get("mobile"):
        if services.tokens.mobile_uid(claim["credential"])!=uid:return None
    elif not services.security.active_session(uid,claim["credential"]):return None
    user=services.roster.get_user(uid)
    if not user:return None
    role=user["role"]
    if role in ("admin","manager"):role="super_admin"
    if role not in ("agent","super_admin","developer"):return None
    if role!="developer" and "cases" not in services.permissions.load().get(role,[]):return None
    return {**user,"id":uid,"role":role}


def serve(ws,services,presence,origin,allowed,slots,*,clock=time.monotonic,max_seconds=1800):
    if presence is None or not valid_origin(origin,allowed) or not slots.acquire(blocking=False):
        ws.close()
        return
    ident=str(uuid.uuid4())
    user=None
    registered=False
    try:
        raw=ws.receive(timeout=8)
        if not isinstance(raw,str) or len(raw)>2048:return
        data=json.loads(raw)
        if not isinstance(data,dict) or data.get("type")!="auth":return
        claim=presence.consume_ticket(data.get("ticket"))
        if not claim or claim.get("origin")!=origin:return
        user=authorize(services,claim)
        if not user:return
        def send(kind,**data):ws.send(json.dumps(dict(type=kind,**data),ensure_ascii=False))
        watermark=services.cases.board_watermark(user["id"],user["role"])
        peers=snapshot(presence,user,"live_board")
        send("ready",**watermark,presence=peers)
        started=last_check=last_ping=last_write=clock()
        while clock()-started<max_seconds:
            incoming=ws.receive(timeout=.8)
            now=clock()
            if incoming:
                if not isinstance(incoming,str) or len(incoming)>2048:return
                data=json.loads(incoming)
                if not isinstance(data,dict):return
                if data.get("type")=="presence" and now-last_write>=.2:
                    user=authorize(services,claim)
                    if not user:return
                    action=data.get("action")
                    if action not in (*RANK,"left"):continue
                    last_write=now
                    try:
                        if action=="left":
                            presence.remove(ident,user["id"])
                            registered=False
                        else:
                            registered=presence.heartbeat(ident,dict(user_id=str(user["id"]),user_name=str(user.get("name") or "Team member")[:70],
                                action=action,case_id=str(data.get("case_id") or "")[:100],field=str(data.get("field") or "")[:60],
                                draft=str(data.get("draft") or "")[:180],workspace="live_board"))
                        presence.bump()
                    except RedisError:pass
            if now-last_check>=1:
                last_check=now
                user=authorize(services,claim)
                if not user:return
                latest=services.cases.board_watermark(user["id"],user["role"])
                if latest!=watermark:
                    watermark=latest
                    # The client fetches an authoritative delta or full snapshot.
                    send("changed",**watermark,events=[])
                current=snapshot(presence,user,"live_board")
                if current!=peers:
                    peers=current
                    send("presence",presence=peers)
            if now-last_ping>=18:
                last_ping=now
                send("ping",ts=int(time.time()))
    except (ConnectionClosed,RedisError,ValueError,TypeError,KeyError,OSError):
        pass
    finally:
        try:
            if registered and user:presence.remove(ident,user["id"]);presence.bump()
        except RedisError:pass
        finally:
            slots.release()
            try:ws.close()
            except (ConnectionClosed,OSError):pass


def register(app,services,presence,slots):
    app.config.setdefault("SOCK_SERVER_OPTIONS",{"ping_interval":25,"max_message_size":4096})
    sock=Sock(app)
    def origins():
        # Explicit configuration; never trust an arbitrary requested origin.
        values=app.config.get("NATIVE_REALTIME_ORIGINS",())
        return frozenset(values) if isinstance(values,(tuple,list,set)) else frozenset()
    @app.post("/api/workspace/realtime-ticket")
    def api_native_workspace_realtime_ticket():
        if not (app.testing or app.config.get('NATIVE_PRODUCTION') is True) or presence is None:return jsonify(error="WebSocket transport not enabled."),503
        data=request.get_json(silent=True)
        # A browser-supplied Origin, when present, must match its requested ticket.
        supplied=request.headers.get("Origin")
        if not isinstance(data,dict) or not valid_origin(data.get("origin"),origins()) or (supplied is not None and supplied!=data.get("origin")):
            return jsonify(error="Invalid realtime origin."),400
        actor=g.native_actor
        if "cases" not in g.native_pages and actor["role"]!="developer":return jsonify(error="Access denied."),403
        mobile=getattr(g,"mobile_authenticated",False)
        credential=getattr(g,"mobile_token_hash",None) if mobile else session.get("web_session_id")
        if not credential:return jsonify(error="Session expired."),401
        try:ticket=presence.issue_ticket({"uid":actor["id"],"origin":data["origin"],"mobile":bool(mobile),"credential":credential})
        except (RedisError,RuntimeError):return jsonify(error="Realtime unavailable. Use SSE or polling."),503
        return jsonify(ticket=ticket,expires_in=45)
    @sock.route("/ws/workspace")
    def native_workspace_socket(ws):
        if not (app.testing or app.config.get('NATIVE_PRODUCTION') is True):
            ws.close()
            return
        serve(ws,services,presence,request.headers.get("Origin",""),origins(),slots)
