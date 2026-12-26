"""Kurtex Live Board (Case Workspace) API & Realtime WebSocket routes."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import shutil
import time
import urllib.parse
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock

from flask import Response, g, jsonify, request, send_file, session, stream_with_context, redirect
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.utils import secure_filename

from backend.ai.live_shop_search import search_live_repair_shops
from backend.core.app_time import chicago_date_str, chicago_now, chicago_timestamp, utc_now
from backend.core.case_snapshot import normalize as normalize_case
from backend.storage import case_store, db as kurtex_db, shift_store, attachment_bucket, web_security
from backend.storage.board_order import (
    OrderConflict,
    add_custom_lane,
    allowed_stages,
    delete_custom_lane,
    infer_issue_category,
    read_custom_lanes,
    read_deleted_builtin_lanes,
    read_expense_types,
    read_issue_categories,
    read_lane_colors,
    read_lane_labels,
    read_order,
    rename_lane,
    reset_order,
    restore_deleted_builtin_lanes,
    save_issue_categories,
    save_order,
)
from backend.storage.board_presence import ACTIONS as PRESENCE_ACTIONS, heartbeat, remove_session, snapshot, workspace_scope
from backend.infrastructure.redis_presence import configured_presence
from backend.storage.case_store import (
    case_delete_permissions,
    clear_live_board_cases,
    remove_live_board_case,
    close_all_live_board_cases,
    is_maintenance_report,
    workspace_attachment_lookup,
    workspace_attachment_write,
    workspace_revision,
    workspace_can_edit,
    workspace_write,
)
from backend.storage.preference_store import (
    get_case_reads,
    get_quick_replies,
    get_workspace_board_prefs,
    manage_shared_workspace_view,
    save_case_reads,
    save_quick_replies,
    save_workspace_board_prefs,
)
from backend.storage.user_store import get_all_user_dicts, get_user

_REALTIME_SALT = "kurtex-workspace-ws-v1"


def _compute_backend_build_id() -> str:
    dep = (os.getenv("RAILWAY_DEPLOYMENT_ID") or os.getenv("RAILWAY_GIT_COMMIT_SHA") or "").strip()
    if dep:
        return dep[:12]
    root = Path(__file__).resolve().parents[2]
    h = hashlib.sha256()
    for rel in ("api/server.py", "api/routes/workspace_board.py", "backend/storage/case_store.py"):
        fp = root / rel
        if fp.is_file():
            st = fp.stat()
            h.update(f"{rel}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
    return h.hexdigest()[:12]


_BACKEND_BUILD_ID = _compute_backend_build_id()
_presence_seq_lock = Lock()
_presence_seq = 0


def _bump_presence_seq() -> int:
    global _presence_seq
    redis = configured_presence()
    if redis is not None:
        from redis.exceptions import RedisError
        try:
            return redis.bump()
        except RedisError:
            return -1
    with _presence_seq_lock:
        _presence_seq += 1
        return _presence_seq


def _get_presence_seq() -> int:
    redis = configured_presence()
    if redis is not None:
        from redis.exceptions import RedisError
        try:
            return redis.cursor()
        except RedisError:
            return -1
    with _presence_seq_lock:
        return _presence_seq


def register_workspace_routes(server, *, write_case=None, undo_case=None, preferences=None):
    """Register all `/api/workspace/*` and `/ws/workspace` endpoints on `server.app`."""
    # Use explicit repository methods only after the coordinated storage switch.
    # Defaults preserve the existing runtime and request-time lookup.
    if write_case is None:
        write_case=lambda *args,**kwargs:workspace_write(*args,**kwargs)
    if undo_case is None:
        undo_case=lambda *args,**kwargs:case_store.undo_workspace_move(*args,**kwargs)
    # Native preferences are supplied as one complete repository. No mixed backend within a request.
    def pref(name,*args,**kwargs):
        if preferences is None:
            return globals()[name](*args,**kwargs)
        return getattr(preferences,name)(*args,**kwargs)
    app = server.app
    sock = server.sock
    logger = server.logger

    def _data_dir() -> Path:
        return server.DATA_DIR

    def _workspace_can_manage(case, user):
        role = server._website_role(user.get("role"))
        if bool(case.get("is_test") or case.get("is_testing")) and role != "developer":
            return False
        raw_aid = str(case.get("agent_id") or "").strip().lower()
        is_unassigned = not raw_aid or raw_aid in ("none", "unassigned", "0")
        return (
            role in ("developer", "super_admin")
            or bool(user.get("id") and str(case.get("agent_id")) == str(user["id"]))
            or bool(user.get("id") and is_unassigned)
        )

    def _workspace_can_move(case, user):
        """Any active team member can move/reassign/claim active non-test cases."""
        role = server._website_role(user.get("role"))
        if bool(case.get("is_test") or case.get("is_testing")) and role != "developer":
            return False
        is_closed = case.get("status") not in ("open", "assigned", "reported") or bool(case.get("closed_at"))
        if is_closed:
            return _workspace_can_manage(case, user)
        return bool(user.get("id")) and role in ("developer", "super_admin", "agent", "manager", "admin")

    def _can_view_live_activity(user):
        """Only managers and developers may view live case/editing activity and teammate action logs."""
        return server._website_role((user or {}).get("role")) in ("developer", "super_admin", "manager", "admin")

    def _workspace_actor():
        """Recheck current membership for writes; the login cookie is not role authority."""
        user = session.get("user")
        if not user:
            return None, (jsonify({"error": "Please sign in again."}), 401)
        token = session.get("workspace_csrf", "")
        if not getattr(g, "mobile_authenticated", False) and (
            not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", ""))
        ):
            return None, (jsonify({"error": "Reload the page before updating reports."}), 403)
        stored = get_user(user["id"])
        if not stored:
            return None, (jsonify({"error": "Your account no longer has access."}), 403)
        role = server._website_role(stored.get("role"))
        if "cases" not in server._load_role_permissions().get(role, []):
            return None, (jsonify({"error": "You do not have access to cases."}), 403)
        return {**stored, "id": user["id"], "role": role}, None

    def _workspace_actor_read():
        """Reads do not require a CSRF header; membership and case permissions still apply."""
        user = session.get("user")
        if not user:
            return None, (jsonify({"error": "Sign in required."}), 401)
        stored = get_user(user["id"])
        if not stored:
            return None, (jsonify({"error": "Access denied."}), 403)
        role = server._website_role(stored.get("role"))
        if "cases" not in server._load_role_permissions().get(role, []):
            return None, (jsonify({"error": "Access denied."}), 403)
        return {**stored, "id": user["id"], "role": role}, None

    def _workspace_board_version(actor):
        """Cheap O(1) SQLite version check; zero JSON parsing for unchanged boards."""
        try:
            ver = kurtex_db.get_version("cases_version", _data_dir())
            signature = f"{ver}:{actor['id']}:{actor['role']}"
            return hashlib.blake2s(signature.encode(), digest_size=12).hexdigest()
        except Exception:
            return None

    def _realtime_signer():
        return URLSafeTimedSerializer(app.secret_key, salt=_REALTIME_SALT)

    _ALLOWED_STAGES = {"", "jbs_plant", "meijer", "dealer_shop", "monitoring", "to_yard", "at_yard", "test"}

    def _is_allowed_stage(stage_val: str) -> bool:
        clean = str(stage_val or "").strip()
        return clean in allowed_stages(_data_dir())
    _ALLOWED_PRIORITIES = {"low", "medium", "high", "normal"}

    def _resolve_active_agent(agent_id: str):
        target_id = str(agent_id or "").strip()
        return next(
            (
                u
                for u in get_all_user_dicts()
                if str(u["id"]) == target_id
                and u.get("role") in ("agent", "super_admin", "developer", "manager", "admin")
            ),
            None,
        )

    from backend.core.quick_reply_rules import normalize_quick_replies as _normalize_quick_replies

    @app.route("/api/workspace/agents")
    def api_workspace_agents():
        """Small, authenticated assignment roster; no role administration data."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        all_users = get_all_user_dicts()
        shift_managed_ids = {
            str(u["id"])
            for u in all_users
            if isinstance(u, dict) and u.get("id") is not None and u.get("role") in ("agent", "super_admin")
        }
        agents = sorted(
            (
                {
                    "id": u["id"],
                    "name": u["name"],
                    "username": u.get("username", ""),
                    "role": server._website_role(u.get("role")),
                    "photo_url": str(u.get("photo_url") or "").strip()
                    or (f"/api/avatar/{u['id']}" if str(u.get("id") or "").isdigit() else ""),
                }
                for u in all_users
                if u.get("role") in ("agent", "super_admin", "developer", "manager", "admin") and u.get("name")
            ),
            key=lambda a: a["name"].casefold(),
        )
        try:
            case_reads = pref("get_case_reads",actor["id"], data_dir=_data_dir())
            quick_replies = pref("get_quick_replies",actor["id"], data_dir=_data_dir())
            workspace_prefs = pref("get_workspace_board_prefs",actor["id"], data_dir=_data_dir())
        except Exception:
            case_reads = {}
            quick_replies = None
            workspace_prefs = {}
        try:
            on_shift_state = shift_store.get_on_shift_state()
        except Exception:
            on_shift_state = {}
        on_duty_set = {str(uid) for uid in (on_shift_state.get("on_duty_user_ids") or [])}
        active_shifts = [
            {
                "id": str(s.get("id") or ""),
                "name": str(s.get("name") or ""),
                "start_time": str(s.get("start_time") or ""),
                "end_time": str(s.get("end_time") or ""),
            }
            for s in (on_shift_state.get("active_shifts") or [])
            if isinstance(s, dict)
        ]
        user_shift_names: dict[str, list[str]] = {}
        for s in (on_shift_state.get("active_shifts") or []):
            if not isinstance(s, dict):
                continue
            sname = str(s.get("name") or "").strip()
            for uid in (s.get("user_ids") or []):
                if sname:
                    user_shift_names.setdefault(str(uid), []).append(sname)
        for a in agents:
            uid = str(a.get("id") or "")
            a["on_duty"] = uid in on_duty_set
            a["shift_managed"] = uid in shift_managed_ids
            a["shift_names"] = user_shift_names.get(uid, [])
        return jsonify({
            "agents": agents,
            "has_configured_shifts": bool(on_shift_state.get("has_configured_shifts")),
            "using_shift_fallback": bool(on_shift_state.get("using_fallback", True)),
            "active_shifts": active_shifts,
            "current_user_id": actor["id"],
            "current_user_name": actor.get("name") or actor.get("first_name") or actor.get("username") or "",
            "current_user_role": actor.get("role", "agent"),
            "can_reassign_any": actor["role"] in ("developer", "super_admin"),
            "case_reads": case_reads,
            "quick_replies": quick_replies,
            "workspace_prefs": workspace_prefs,
            "custom_lanes": read_custom_lanes(_data_dir()),
            "deleted_builtin_lanes": read_deleted_builtin_lanes(_data_dir()),
            "lane_labels": read_lane_labels(_data_dir()),
            "lane_colors": read_lane_colors(_data_dir()),
            "issue_categories": read_issue_categories(_data_dir()),
            "expense_types": read_expense_types(_data_dir()),
        })

    def expense_options_for_case(case_id):
        """The team's options, plus whatever this case already uses."""
        options = list(read_expense_types(_data_dir()))
        saved = (case_store.get_case(case_id) or {}).get("expenses") if case_id else None
        options.extend(item["type"].strip() for item in saved or [] if isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"].strip())
        return options

    from api.routes.workspace_mutations import register as register_workspace_mutations
    api_workspace_write=register_workspace_mutations(app,logger,actor_lookup=_workspace_actor,
        issue_categories=lambda:read_issue_categories(_data_dir()),allowed_stage=_is_allowed_stage,
        users=get_all_user_dicts,resolve_active_agent=_resolve_active_agent,
        serialize_case=lambda case:server.serialize_case(case),normalize_notes=lambda notes:server._normalize_case_notes(notes),
        workspace_revision=workspace_revision,write_case=write_case,undo_case=undo_case,
        expense_options=expense_options_for_case)

    @app.route("/api/workspace/cases/<case_id>", methods=["DELETE"])
    def api_workspace_delete_case(case_id):
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("confirm") is not True:
            return jsonify({"error": "Confirm the case deletion first."}), 400
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", case_id):
            return jsonify({"error": "Invalid case ID."}), 400
        mode = data.get("mode")
        if mode not in ("board", "permanent") or not isinstance(data.get("revision"), str):
            return jsonify({"error": "Choose a deletion option and reload the case."}), 400
        # Resolve and verify the exact file target before any database mutation.
        uploads = (_data_dir() / "workspace_uploads").resolve()
        folder = uploads / case_id
        if not uploads.is_relative_to(_data_dir().resolve()) or folder.is_symlink() or folder.resolve().parent != uploads:
            return jsonify({"error": "Case upload path is invalid."}), 400
        try:
            result = remove_live_board_case(actor, case_id, mode=mode, revision=data["revision"])
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        except Exception:
            logger.exception("Case deletion failed")
            return jsonify({"error": "The case could not be deleted. Please retry."}), 503
        result.pop("media_ids", [])
        cleanup_pending = False
        if mode == "permanent":
            # The recycle bin keeps the canonical case and attachment references.
            # Keep local and object-store bytes intact until a separate reviewed purge.
            try:
                server.fleet_knowledge_store.delete_case(case_id)
            except Exception:
                cleanup_pending = True
                logger.exception("Case recycled; search-index cleanup pending for %s", case_id)
        return jsonify({"ok": True, **result, "file_cleanup_pending": cleanup_pending})

    from api.routes.workspace_attachments import register as register_attachments
    api_workspace_direct_start, api_workspace_direct_finish, api_workspace_attachment_upload, api_workspace_attachment_file, api_workspace_attachment_new_version, api_workspace_attachment_version_file, api_workspace_attachments_bulk = register_attachments(server, _data_dir, _workspace_actor, _workspace_actor_read)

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
        token = session.get("web_session_id")
        mobile = bool(getattr(g, "mobile_authenticated", False))
        if not mobile and not web_security.valid(_data_dir(), actor["id"], token, require_browser_link=True):
            return jsonify({"error": "Sign in again."}), 401
        ticket = _realtime_signer().dumps({"uid": str(actor["id"]), "origin": origin,
            "session_id": web_security.digest(token) if token and not mobile else "",
            "mobile": mobile})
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
            if not signed.get("mobile") and not web_security.valid_realtime_session(_data_dir(), user_id, signed.get("session_id")):
                return None
            stored = get_user(user_id)
            if not stored:
                return None
            role = server._website_role(stored.get("role"))
            if "cases" not in server._load_role_permissions().get(role, []):
                return None
            return {"id": user_id, "role": role}

        actor = authorized_actor()
        if not actor:
            ws.close()
            return
        version = _workspace_board_version(actor)
        cursor = kurtex_db.get_latest_event_cursor(_data_dir())
        ws_session_id = str(uuid.uuid4())
        ws_has_presence = False
        u_rec = get_user(user_id) or {}
        u_name = str(u_rec.get("name") or u_rec.get("first_name") or "Teammate").strip() or "Teammate"
        ws_cur_action, ws_cur_case, ws_cur_field, ws_cur_draft = "idle", "", "", ""
        # A transport connection alone is not evidence of active board usage.
        pres_seq = _get_presence_seq()
        ws.send(json.dumps({
            "type": "ready",
            "version": version,
            "cursor": cursor,
            "presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor)),
        }))
        last_heartbeat = last_auth_check = last_version_check = connected_at = time.monotonic()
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
                    next_version = _workspace_board_version(actor)
                    if next_version != version:
                        version = next_version
                        events = kurtex_db.get_events_since(cursor, limit=50, data_dir=_data_dir())
                        if events:
                            cursor = events[-1]["cursor"]
                        else:
                            cursor = kurtex_db.get_latest_event_cursor(_data_dir())
                        ws.send(json.dumps({"type": "changed", "version": version, "cursor": cursor, "events": events}))
                next_pres_seq = _get_presence_seq()
                if next_pres_seq != pres_seq:
                    pres_seq = next_pres_seq
                    ws.send(json.dumps({"type": "presence", "presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor))}))
                if now - last_heartbeat >= 20:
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
        stream_token = session.get("web_session_id")
        stream_mobile = bool(getattr(g, "mobile_authenticated", False))
        try:
            max_seconds = max(1.0, min(float(request.args.get("max_seconds") or 75), 110.0))
        except (TypeError, ValueError):
            max_seconds = 75.0
        version = _workspace_board_version(actor)
        cursor = kurtex_db.get_latest_event_cursor(_data_dir())
        sse_session_id = str(uuid.uuid4())
        sse_has_presence = False
        # SSE is receive-only. New clients explicitly register via HTTP.
        # Retain legacy stream registration until older clients refresh.
        if request.args.get("presence") != "passive":
            try:
                heartbeat(sse_session_id, user_id, user_name, "idle", "", "", _data_dir())
                sse_has_presence = True
                _bump_presence_seq()
            except Exception:
                pass
        pres_seq = _get_presence_seq()

        def _fmt_sse(ev_name, payload):
            return f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        def _stream():
            nonlocal version, cursor, pres_seq
            started = time.monotonic()
            last_ping = last_auth_check = started
            try:
                yield "retry: 1500\n\n"
                yield _fmt_sse("ready", {
                    "version": version,
                    "cursor": cursor,
                    "presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor)),
                })
                while (time.monotonic() - started) < max_seconds:
                    time.sleep(0.55)
                    if time.monotonic() - last_auth_check >= 5:
                        last_auth_check = time.monotonic()
                        if not stream_mobile and not web_security.valid(_data_dir(), user_id, stream_token, require_browser_link=True):
                            return
                    next_version = _workspace_board_version(actor)
                    if next_version != version:
                        version = next_version
                        events = kurtex_db.get_events_since(cursor, limit=50, data_dir=_data_dir())
                        if events:
                            cursor = events[-1]["cursor"]
                        else:
                            cursor = kurtex_db.get_latest_event_cursor(_data_dir())
                        yield _fmt_sse("changed", {"version": version, "cursor": cursor, "events": events})
                    next_pres_seq = _get_presence_seq()
                    if next_pres_seq != pres_seq:
                        pres_seq = next_pres_seq
                        yield _fmt_sse("presence", {"presence": snapshot(user_id, _data_dir(), include_activity=_can_view_live_activity(actor))})
                    now = time.monotonic()
                    if now - last_ping >= 18.0:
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

    from api.routes.workspace_configuration import register as register_configuration
    (api_workspace_order, api_workspace_order_reset, api_workspace_board_close_all, api_workspace_board_clear, api_workspace_lanes, api_workspace_lanes_restore, api_workspace_lane_manage, api_workspace_issue_categories) = register_configuration(app, _data_dir, _workspace_actor, _workspace_actor_read)

    from api.routes.workspace_history import register as register_history
    api_workspace_history=register_history(app,_workspace_actor_read,server.load_cases,is_maintenance_report,case_store.get_global_workspace_history,
                     get_all_user_dicts,server._website_role,_can_view_live_activity)

    @app.route("/api/workspace/version", methods=["GET"])
    def api_workspace_version():
        """Lightweight backend build identifier for live update checks."""
        resp = jsonify({"ok": True, "build_id": _BACKEND_BUILD_ID})
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    @app.route("/api/workspace/presence", methods=["GET", "POST"])
    def api_workspace_presence():
        """Authenticated, workspace-specific presence roster and heartbeat."""
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            try:
                scope = workspace_scope(request.args.get("workspace"))
                return jsonify(snapshot(actor["id"], _data_dir(), include_activity=_can_view_live_activity(actor), workspace=scope))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid collaboration session."}), 400
        try:
            scope = workspace_scope(data.get("workspace"), data.get("field", ""))
            heartbeat(
                data.get("session_id"),
                actor["id"],
                actor.get("name") or actor.get("first_name") or "Team member",
                data.get("action", "idle"),
                data.get("case_id", ""),
                data.get("field", ""),
                _data_dir(),
                draft=data.get("draft", ""),
                workspace=scope,
            )
            if scope == "live_board":
                _bump_presence_seq()
            return jsonify(snapshot(actor["id"], _data_dir(), include_activity=_can_view_live_activity(actor), workspace=scope))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/workspace/board")
    def api_workspace_board():
        """Compact active board with incremental cursor delta sync."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        since = request.args.get("since", "")[:64]
        version = _workspace_board_version(actor)
        latest_cursor = kurtex_db.get_latest_event_cursor(_data_dir())
        if since and version and hmac.compare_digest(since, version):
            return jsonify({"unchanged": True, "version": version, "cursor": latest_cursor, "build_id": _BACKEND_BUILD_ID})

        from backend.core.board_presentation import _agent_key, summarize_board_case

        def _summarize_board_case(c, roster_by_id):
            return summarize_board_case(c,roster_by_id,actor=actor,serialize_case=server.serialize_case,
                can_manage=_workspace_can_manage,can_move=_workspace_can_move,can_edit=workspace_can_edit,
                delete_permissions=case_delete_permissions,revision=workspace_revision)

        cursor_raw = request.args.get("cursor", "").strip()
        if cursor_raw.isdecimal():
            req_cursor = int(cursor_raw)
            if 0 < req_cursor <= latest_cursor and server.load_cases is server._DEFAULT_LOAD_CASES:
                events = kurtex_db.get_events_since(req_cursor, limit=85, data_dir=_data_dir())
                if 0 < len(events) <= 80:
                    changed_ids = list(dict.fromkeys(e["case_id"] for e in events if e.get("case_id")))
                    roster_by_id = {
                        _agent_key(u.get("id")): u
                        for u in get_all_user_dicts()
                        if isinstance(u, dict) and u.get("id") is not None
                    }
                    upserted = []
                    removed_ids = []
                    for cid in changed_ids:
                        raw_case = case_store.get_case(cid)
                        if not raw_case:
                            removed_ids.append(cid)
                            continue
                        c = normalize_case(raw_case)
                        active_board_item = (
                            is_maintenance_report(c)
                            and not c.get("board_hidden")
                            and c.get("status") == "reported"
                            and not c.get("closed_at")
                            and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12"
                        )
                        if active_board_item:
                            upserted.append(_summarize_board_case(c, roster_by_id))
                        else:
                            removed_ids.append(cid)
                    return jsonify({
                        "unchanged": False,
                        "delta": True,
                        "cursor": events[-1]["cursor"],
                        "version": version,
                        "upserted": upserted,
                        "removed_ids": removed_ids,
                    })

        def _read_board_cases():
            if (
                server.load_cases is server._DEFAULT_LOAD_CASES
                and case_store._storage_dir().resolve() == _data_dir().resolve()
            ):
                g.case_data_stale = False
                rows = case_store.get_workspace_board_cases("2026-10-12")
                return [normalize_case(c) for c in rows]
            cases = server.load_cases()
            return [
                c
                for c in cases
                if is_maintenance_report(c)
                and not c.get("board_hidden")
                and c.get("status") == "reported"
                and not c.get("closed_at")
                and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12"
            ]

        board = _read_board_cases()
        after = _workspace_board_version(actor)
        if after != version:
            board = _read_board_cases()
            version = _workspace_board_version(actor)
            latest_cursor = kurtex_db.get_latest_event_cursor(_data_dir())
        else:
            version = after
        board.sort(key=lambda c: c.get("reported_at") or c.get("opened_at") or "", reverse=True)
        roster_by_id = {
            _agent_key(u.get("id")): u
            for u in get_all_user_dicts()
            if isinstance(u, dict) and u.get("id") is not None
        }
        summaries = [_summarize_board_case(c, roster_by_id) for c in board]
        return jsonify({
            "cases": summaries,
            "total": len(board),
            "has_more": False,
            "version": version,
            "cursor": latest_cursor,
            "build_id": _BACKEND_BUILD_ID,
            "unchanged": False,
        })

    from api.routes.workspace_insights import register as register_insights
    def case_lookup(raw_id):
        if server.load_cases is server._DEFAULT_LOAD_CASES and case_store._storage_dir().resolve()==_data_dir().resolve():
            raw,ambiguous=case_store.get_case_or_prefix(raw_id)
            return (normalize_case(raw) if raw else None),ambiguous
        matches=[x for x in server.load_cases() if str(x.get("id") or "")==raw_id or str(x.get("id") or "").startswith(raw_id)]
        return (matches[0] if len(matches)==1 else None),len(matches)>1
    api_workspace_case_ai_insights,api_workspace_shops=register_insights(app,logger,_workspace_actor_read,
        lambda:server.load_cases(),case_lookup,is_maintenance_report,lambda c:server.is_testing(c),
        lambda c:server.is_history_test_case(c),lambda x:server.fmt_dt(x),lambda *a,**k:server._cf_ai(*a,**k))

    @app.route("/api/workspace/quick-replies", methods=["GET", "PUT"])
    def api_workspace_quick_replies():
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify({
                "ok": True,
                "quick_replies": pref("get_quick_replies",actor["id"], data_dir=_data_dir()),
            })
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid quick replies payload."}), 400
        if data.get("reset") is True:
            pref("save_quick_replies",actor["id"], None, data_dir=_data_dir())
            return jsonify({"ok": True, "quick_replies": None})
        try:
            cleaned = _normalize_quick_replies(data.get("quick_replies"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        saved = pref("save_quick_replies",actor["id"], cleaned, data_dir=_data_dir())
        return jsonify({"ok": True, "quick_replies": saved})

    @app.route("/api/workspace/read-state", methods=["POST"])
    def api_workspace_read_state():
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid read state payload."}), 400
        default_ts = utc_now().isoformat()
        updates = {}
        raw_reads = data.get("reads")
        if isinstance(raw_reads, dict):
            for cid, ts in list(raw_reads.items())[:300]:
                key = str(cid or "").strip()[:120]
                if key:
                    val = str(ts or "").strip()[:64] or default_ts
                    updates[key] = val
        elif data.get("case_id"):
            key = str(data.get("case_id") or "").strip()[:120]
            val = str(data.get("seen_at") or "").strip()[:64] or default_ts
            if key:
                updates[key] = val
        if not updates:
            return jsonify({"error": "Choose at least one case to mark as read."}), 400
        merged = pref("save_case_reads",actor["id"], updates, data_dir=_data_dir())
        return jsonify({"ok": True, "case_reads": merged})

    @app.route("/api/workspace/cases/bulk", methods=["POST"])
    def api_workspace_cases_bulk():
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid bulk update payload."}), 400
        raw_ids = data.get("case_ids")
        if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 100:
            return jsonify({"error": "Select between 1 and 100 cases."}), 400
        case_ids = list(dict.fromkeys(str(cid).strip() for cid in raw_ids if str(cid or "").strip()))
        if not case_ids:
            return jsonify({"error": "Select at least one valid case."}), 400

        action = str(data.get("action") or "update").strip().lower()
        if action not in ("update", "close", "reopen"):
            return jsonify({"error": "Choose a valid bulk action."}), 400

        target = None
        has_agent = "agent_id" in data and str(data.get("agent_id") or "").strip() != ""
        has_stage = "board_stage" in data and data.get("board_stage") is not None
        has_priority = "priority" in data and str(data.get("priority") or "").strip() != ""

        if action == "update":
            if not (has_agent or has_stage or has_priority):
                return jsonify({"error": "Choose an agent, workflow stage, or priority to apply."}), 400
            if has_agent:
                target = _resolve_active_agent(str(data.get("agent_id") or ""))
                if not target:
                    return jsonify({"error": "Choose an active agent from the team."}), 400
                target_dict = {
                    "id": target["id"],
                    "name": target["name"],
                    "username": target.get("username", ""),
                }
            else:
                target_dict = None
            stage_val = None
            if has_stage:
                stage_val = str(data.get("board_stage") or "").strip()
                if not _is_allowed_stage(stage_val):
                    return jsonify({"error": "Choose a valid workflow stage."}), 400
            prio_val = None
            if has_priority:
                prio_val = str(data.get("priority") or "").strip().lower()
                if prio_val not in _ALLOWED_PRIORITIES:
                    return jsonify({"error": "Choose a valid priority."}), 400

        updated_ids = []
        skipped = []
        for cid in case_ids:
            raw_case = case_store.get_case(cid)
            if not raw_case:
                skipped.append({"id": cid, "reason": "Case not found."})
                continue
            try:
                cur = raw_case
                if action == "close":
                    write_case(
                        actor,
                        {"action": "close", "revision": workspace_revision(cur)},
                        cid,
                    )
                elif action == "reopen":
                    write_case(
                        actor,
                        {"action": "reopen", "revision": workspace_revision(cur)},
                        cid,
                    )
                else:
                    if prio_val is not None and str(cur.get("priority") or "normal") != prio_val:
                        cur = write_case(
                            actor,
                            {
                                "action": "edit",
                                "revision": workspace_revision(cur),
                                "fields": {"priority": prio_val},
                                "base_fields": {"priority": str(cur.get("priority") or "")},
                            },
                            cid,
                        )
                    if target_dict is not None and stage_val is not None:
                        write_case(
                            actor,
                            {
                                "action": "move",
                                "revision": workspace_revision(cur),
                                "target": target_dict,
                                "stage": stage_val,
                                "allow_concurrent_move": True,
                            },
                            cid,
                        )
                    elif target_dict is not None:
                        write_case(
                            actor,
                            {
                                "action": "reassign",
                                "revision": workspace_revision(cur),
                                "target": target_dict,
                                "allow_concurrent_move": True,
                            },
                            cid,
                        )
                    elif stage_val is not None:
                        write_case(
                            actor,
                            {
                                "action": "stage",
                                "revision": workspace_revision(cur),
                                "stage": stage_val,
                                "allow_concurrent_move": True,
                            },
                            cid,
                        )
                updated_ids.append(cid)
            except (PermissionError, LookupError, ValueError) as exc:
                skipped.append({"id": cid, "reason": str(exc)})
            except Exception:
                logger.exception("Bulk update failed for %s", cid)
                skipped.append({"id": cid, "reason": "Unexpected save error."})

        return jsonify({
            "ok": True,
            "updated_ids": updated_ids,
            "updated_count": len(updated_ids),
            "skipped": skipped,
        })

    @app.route("/api/workspace/preferences", methods=["GET", "PUT"])
    def api_workspace_preferences():
        """Read or update per-user Live Board UI, alerts, AI, toolbar & saved views preferences."""
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify({
                "ok": True,
                "preferences": pref("get_workspace_board_prefs",actor["id"], data_dir=_data_dir()),
            })
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid workspace preferences payload."}), 400
        saved = pref("save_workspace_board_prefs",
            actor["id"],
            data,
            data_dir=_data_dir(),
            owner_name=str(actor.get("name") or actor.get("first_name") or ""),
        )
        return jsonify({
            "ok": True,
            "preferences": saved,
        })

    @app.route("/api/workspace/shared-views/<view_id>", methods=["PUT", "DELETE"])
    def api_workspace_shared_view(view_id):
        """Allow creator or manager/developer to edit, unshare, or delete a shared filter."""
        actor, error = _workspace_actor()
        if error:
            return error
        is_mgr = _can_view_live_activity(actor)
        if request.method == "DELETE":
            status, shared_views = pref("manage_shared_workspace_view",
                view_id,
                actor_id=str(actor["id"]),
                is_manager=is_mgr,
                delete=True,
                data_dir=_data_dir(),
            )
        else:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "Invalid shared view payload."}), 400
            status, shared_views = pref("manage_shared_workspace_view",
                view_id,
                actor_id=str(actor["id"]),
                is_manager=is_mgr,
                delete=False,
                updates=data,
                data_dir=_data_dir(),
            )
        if status == "not_found":
            return jsonify({"error": "Shared filter not found."}), 404
        if status == "forbidden":
            return jsonify({"error": "Only the filter creator or a manager/developer can modify this shared filter."}), 403
        if status == "invalid":
            return jsonify({"error": "Invalid shared filter details."}), 400
        return jsonify({
            "ok": True,
            "shared_views": shared_views,
            "preferences": pref("get_workspace_board_prefs",actor["id"], data_dir=_data_dir()),
        })

    # Expose functions on `server` for backwards compatibility with callers/tests
    server._workspace_can_manage = _workspace_can_manage
    server._workspace_can_move = _workspace_can_move
    server._workspace_actor = _workspace_actor
    server._workspace_actor_read = _workspace_actor_read
    server._workspace_board_version = _workspace_board_version
    server._realtime_signer = _realtime_signer
    server.api_workspace_agents = api_workspace_agents
    server.api_workspace_write = api_workspace_write
    server.api_workspace_attachment_upload = api_workspace_attachment_upload
    server.api_workspace_attachment_file = api_workspace_attachment_file
    server.api_workspace_realtime_ticket = api_workspace_realtime_ticket
    server.workspace_socket = workspace_socket
    server.api_workspace_order = api_workspace_order
    server.api_workspace_presence = api_workspace_presence
    server.api_workspace_board = api_workspace_board
    server.api_workspace_case_ai_insights = api_workspace_case_ai_insights
    server._search_live_route_shops = search_live_repair_shops
    server.api_workspace_preferences = api_workspace_preferences
    server.api_workspace_shops = api_workspace_shops
    server.api_workspace_history = api_workspace_history
