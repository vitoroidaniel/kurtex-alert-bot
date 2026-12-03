"""Live Board realtime: explicit request and domain dependencies."""
from __future__ import annotations
import hmac
import json
import time
import urllib.parse
import uuid
from flask import Response
from flask import jsonify
from flask import request
from flask import session
from flask import stream_with_context
from itsdangerous import BadSignature
from itsdangerous import SignatureExpired
from backend.storage import db as kurtex_db


def register_realtime(*,
    app,
    sock,
    _website_role,
    _load_role_permissions,
    get_user,
    _bump_presence_seq,
    heartbeat,
    remove_session,
    snapshot,
    _data_dir,
    _can_view_live_activity,
    _workspace_actor,
    _workspace_actor_read,
    _workspace_board_version,
    _realtime_signer,
    _BACKEND_BUILD_ID,
    PRESENCE_ACTIONS,
):
    @app.route("/api/workspace/realtime-ticket", methods=["POST"])
    def api_workspace_realtime_ticket():
        actor, error = _workspace_actor_read()
        if error:
            return error
        payload = request.get_json(silent=True) or {}
        origin = str(payload.get("origin") or "")
        parsed = urllib.parse.urlsplit(origin)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.netloc
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            return jsonify({"error": "Invalid realtime origin."}), 400
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
            return jsonify({"error": "Realtime requires HTTPS."}), 400
        ticket = _realtime_signer().dumps({"uid": str(actor["id"]), "origin": origin})
        return jsonify({"ticket": ticket, "expires_in": 45})

    @sock.route("/ws/workspace")
    def workspace_socket(ws):
        try:
            raw = ws.receive(timeout=8)
            message = json.loads(raw or "null")
            if not isinstance(message, dict) or message.get("type") != "auth":
                ws.close()
                return
            signed = _realtime_signer().loads(str(message.get("ticket") or ""), max_age=45)
            if not hmac.compare_digest(str(signed.get("origin") or ""), str(request.headers.get("Origin") or "")):
                ws.close()
                return
            user_id = int(signed["uid"])
        except (ValueError, TypeError, KeyError, BadSignature, SignatureExpired, OSError):
            ws.close()
            return

        def authorized_actor():
            stored = get_user(user_id)
            if not stored:
                return None
            role = _website_role(stored.get("role"))
            if "cases" not in _load_role_permissions().get(role, []):
                return None
            return {"id": user_id, "role": role}

        actor = authorized_actor()
        if not actor:
            ws.close()
            return
        cursor = kurtex_db.get_latest_event_cursor(_data_dir())
        version = _workspace_board_version(actor)
        ws_session_id = str(uuid.uuid4())
        ws_has_presence = False
        u_rec = get_user(user_id) or {}
        u_name = str(u_rec.get("name") or u_rec.get("first_name") or "Teammate").strip() or "Teammate"
        ws_cur_action, ws_cur_case, ws_cur_field, ws_cur_draft = "idle", "", "", ""
        try:
            heartbeat(ws_session_id, user_id, u_name, "idle", "", "", _data_dir())
            ws_has_presence = True
            _bump_presence_seq()
        except Exception:
            pass
        pres_seq = kurtex_db.get_version('workspace_presence_version', _data_dir())
        ws.send(json.dumps({
            "type": "ready",
            "version": version,
            "cursor": cursor,
            "presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor)),
        }))
        last_heartbeat = last_auth_check = last_version_check = connected_at = time.monotonic()
        # A commit between the initial cursor and version reads must still be replayed.
        backlog = True
        from backend.core.realtime_versions import stream_version
        try:
            while True:
                incoming = ws.receive(timeout=0.35)
                if incoming:
                    try:
                        in_msg = json.loads(incoming)
                    except (TypeError, ValueError):
                        in_msg = None
                    if isinstance(in_msg, dict) and in_msg.get("type") == "presence":
                        p_act = str(in_msg.get("action") or "idle").strip().lower()
                        if p_act in PRESENCE_ACTIONS:
                            u_rec = get_user(user_id) or {}
                            u_name = str(u_rec.get("name") or u_rec.get("first_name") or "Teammate").strip() or "Teammate"
                            ws_cur_action = p_act
                            ws_cur_case = str(in_msg.get("case_id") or "")[:100]
                            ws_cur_field = str(in_msg.get("field") or "")[:60]
                            ws_cur_draft = str(in_msg.get("draft") or "")[:180]
                            try:
                                heartbeat(
                                    ws_session_id,
                                    user_id,
                                    u_name,
                                    ws_cur_action,
                                    ws_cur_case,
                                    ws_cur_field,
                                    _data_dir(),
                                    draft=ws_cur_draft,
                                )
                                ws_has_presence = p_act != "left"
                                _bump_presence_seq()
                            except ValueError:
                                pass
                now = time.monotonic()
                if now - connected_at > 1800:
                    ws.close()
                    return
                if now - last_auth_check >= 25:
                    actor = authorized_actor()
                    if not actor:
                        ws.close()
                        return
                    last_auth_check = now
                if now - last_version_check >= 0.8:
                    last_version_check = now
                    next_version = _workspace_board_version(actor, stream=True)
                    if next_version != version or backlog:
                        version_changed = next_version != version
                        version = next_version
                        events = kurtex_db.get_events_since(cursor, limit=50, data_dir=_data_dir())
                        backlog = len(events) == 50
                        if events:
                            cursor = events[-1]["cursor"]
                        if events or version_changed:
                            ws.send(json.dumps({"type": "changed", "version": version, "cursor": cursor, "events": events}))
                next_pres_seq = stream_version('workspace_presence_version', _data_dir())
                if next_pres_seq != pres_seq:
                    pres_seq = next_pres_seq
                    ws.send(json.dumps({"type": "presence", "presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor))}))
                if now - last_heartbeat >= 20:
                    if ws_has_presence and ws_cur_action != "left":
                        try:
                            heartbeat(
                                ws_session_id,
                                user_id,
                                u_name,
                                ws_cur_action,
                                ws_cur_case,
                                ws_cur_field,
                                _data_dir(),
                                draft=ws_cur_draft,
                            )
                        except Exception:
                            pass
                    ws.send(json.dumps({"type": "heartbeat"}))
                    last_heartbeat = now
        except Exception:
            return
        finally:
            if ws_has_presence:
                try:
                    remove_session(ws_session_id, _data_dir())
                    _bump_presence_seq()
                except Exception:
                    pass

    @app.route("/api/workspace/stream", methods=["GET"])
    def api_workspace_stream():
        """Same-origin SSE fallback stream for live board deltas & edit presence."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        user_id = int(actor["id"])
        user_name = str(actor.get("name") or actor.get("first_name") or "Teammate").strip() or "Teammate"
        try:
            max_seconds = max(1.0, min(float(request.args.get("max_seconds") or 75), 110.0))
        except (TypeError, ValueError):
            max_seconds = 75.0
        cursor = kurtex_db.get_latest_event_cursor(_data_dir())
        version = _workspace_board_version(actor)
        last_event_id = request.headers.get("Last-Event-ID", "")
        resume = (
            last_event_id.isascii() and last_event_id.isdecimal()
            and len(last_event_id) <= 19 and int(last_event_id) <= cursor
        )
        if resume:
            cursor = int(last_event_id)
        sse_session_id = str(uuid.uuid4())
        sse_has_presence = False
        try:
            heartbeat(sse_session_id, user_id, user_name, "idle", "", "", _data_dir())
            sse_has_presence = True
            _bump_presence_seq()
        except Exception:
            pass
        pres_seq = kurtex_db.get_version('workspace_presence_version', _data_dir())

        def _fmt_sse(ev_name, payload, event_id=None):
            prefix = "" if event_id is None else f"id: {event_id}\n"
            return f"{prefix}event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        def _stream():
            nonlocal version, cursor, pres_seq
            started = time.monotonic()
            last_ping = last_auth_check = started
            backlog = True
            from backend.core.realtime_versions import stream_version
            try:
                yield "retry: 1500\n\n"
                yield _fmt_sse("ready", {
                    "version": version,
                    "cursor": cursor,
                    "presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor)),
                }, cursor)
                while (time.monotonic() - started) < max_seconds:
                    time.sleep(0.55)
                    now = time.monotonic()
                    if now - last_auth_check >= 25:
                        current_actor, error = _workspace_actor_read()
                        if error or current_actor["role"] != actor["role"]:
                            return
                        last_auth_check = now
                    next_version = _workspace_board_version(actor, stream=True)
                    if next_version != version or backlog:
                        version_changed = next_version != version
                        version = next_version
                        events = kurtex_db.get_events_since(cursor, limit=50, data_dir=_data_dir())
                        backlog = len(events) == 50
                        if events:
                            cursor = events[-1]["cursor"]
                        if events or version_changed:
                            yield _fmt_sse("changed", {"version": version, "cursor": cursor, "events": events}, cursor)
                    next_pres_seq = stream_version('workspace_presence_version', _data_dir())
                    if next_pres_seq != pres_seq:
                        pres_seq = next_pres_seq
                        yield _fmt_sse("presence", {"presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor))})
                    now = time.monotonic()
                    if now - last_ping >= 5.0:
                        last_ping = now
                        if sse_has_presence:
                            try:
                                heartbeat(sse_session_id, user_id, user_name, "idle", "", "", _data_dir())
                            except Exception:
                                pass
                        yield _fmt_sse("ping", {"ts": int(time.time())})
            finally:
                if sse_has_presence:
                    try:
                        remove_session(sse_session_id, _data_dir())
                        _bump_presence_seq()
                    except Exception:
                        pass

        return Response(
            stream_with_context(_stream()),
            content_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


    @app.route("/api/workspace/version", methods=["GET"])
    def api_workspace_version():
        """Lightweight backend build identifier for live update checks."""
        resp = jsonify({"ok": True, "build_id": _BACKEND_BUILD_ID})
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    @app.route("/api/workspace/presence", methods=["GET", "POST"])
    def api_workspace_presence():
        """Return live team members, or record a short-lived authenticated session."""
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify(snapshot(actor["id"], _data_dir(), include_activity=_can_view_live_activity(actor)))
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid collaboration session."}), 400
        try:
            heartbeat(
                data.get("session_id"),
                actor["id"],
                actor.get("name") or actor.get("first_name") or "Team member",
                data.get("action", "idle"),
                data.get("case_id", ""),
                data.get("field", ""),
                _data_dir(),
                draft=data.get("draft", ""),
            )
            _bump_presence_seq()
            return jsonify(snapshot(actor["id"], _data_dir(), include_activity=_can_view_live_activity(actor)))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    return (
        api_workspace_realtime_ticket,
        workspace_socket,
        api_workspace_stream,
        api_workspace_version,
        api_workspace_presence,
    )
