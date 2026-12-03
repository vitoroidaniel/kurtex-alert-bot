"""Kurtex Live Board (Case Workspace) API & Realtime WebSocket routes."""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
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

from flask import Response, g, jsonify, request, send_file, session, stream_with_context
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.utils import secure_filename

from backend.domains.shop_search import search_live_repair_shops
from backend.core.app_time import chicago_date_str, chicago_now, chicago_timestamp, utc_now
from backend.core.case_snapshot import normalize as normalize_case
from backend.storage import case_store, db as kurtex_db, shift_store
from backend.storage.board_order import (
    OrderConflict,
    add_custom_lane,
    allowed_stages,
    delete_custom_lane,
    infer_issue_category,
    read_custom_lanes,
    read_deleted_builtin_lanes,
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
from backend.storage.board_presence import ACTIONS as PRESENCE_ACTIONS, heartbeat, remove_session, snapshot
from backend.storage.case_store import (
    case_delete_permissions,
    clear_live_board_cases,
    remove_live_board_case,
    close_all_live_board_cases,
    is_maintenance_report,
    workspace_attachment_lookup,
    workspace_attachment_write,
    workspace_revision,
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
    for rel in ("api/app.py", "api/routes/workspace_board.py", "backend/storage/case_store.py"):
        # Railway deployments supply the commit hash; local builds include the composition root.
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
    with _presence_seq_lock:
        _presence_seq += 1
        return _presence_seq


def _get_presence_seq() -> int:
    with _presence_seq_lock:
        return _presence_seq


def register_workspace_routes(server):
    """Register all `/api/workspace/*` and `/ws/workspace` endpoints on `server.app`."""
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

    def _workspace_board_version(actor, stream=False):
        """Authoritative version for HTTP; short-lived shared cache only for streams."""
        try:
            if stream:
                from backend.core.realtime_versions import stream_version
                ver = stream_version("cases_version", _data_dir())
            else:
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
    _ALLOWED_QUICK_REPLY_ICONS = {
        "ph-phone-outgoing", "ph-wrench", "ph-package", "ph-receipt", "ph-check-circle",
        "ph-road-horizon", "ph-map-pin", "ph-truck", "ph-shield-check", "ph-chat-dots",
        "ph-lightning", "ph-clock", "ph-warning", "ph-note", "ph-currency-dollar",
        "ph-snowflake", "ph-thermometer",
    }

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

    def _normalize_quick_replies(items) -> list[dict]:
        if not isinstance(items, list) or len(items) > 40:
            raise ValueError("Quick replies must be a list of up to 40 templates.")
        cleaned = []
        seen_slashes = set()
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise ValueError("Invalid quick reply entry.")
            label = re.sub(r"\s+", " ", str(raw.get("label") or "").strip())[:48]
            text_body = str(raw.get("text") or "").strip()[:600]
            if not label or not text_body:
                raise ValueError("Each quick reply needs a title and message.")
            raw_slash = str(raw.get("slash") or raw.get("command") or label).lstrip("/").strip().lower()
            slash = re.sub(r"[^a-z0-9_-]+", "", raw_slash)[:24] or f"reply{idx + 1}"
            base_slash = slash
            suffix = 2
            while slash in seen_slashes:
                slash = f"{base_slash[:20]}{suffix}"
                suffix += 1
            seen_slashes.add(slash)
            icon = str(raw.get("icon") or "ph-lightning").strip()
            if icon not in _ALLOWED_QUICK_REPLY_ICONS:
                icon = "ph-lightning"
            raw_id = re.sub(r"[^a-zA-Z0-9_-]+", "", str(raw.get("id") or ""))[:40]
            cleaned.append({
                "id": raw_id or f"qr-{slash}",
                "slash": slash,
                "label": label,
                "icon": icon,
                "text": text_body,
                "custom": bool(raw.get("custom", True)),
            })
        return cleaned


    from api.routes.workspace.agents import register_agents
    (
        api_workspace_agents,
    ) = register_agents(
        app=app,
        _website_role=lambda *args, **kwargs: server._website_role(*args, **kwargs),
        get_all_user_dicts=lambda *args, **kwargs: get_all_user_dicts(*args, **kwargs),
        read_custom_lanes=lambda *args, **kwargs: read_custom_lanes(*args, **kwargs),
        read_deleted_builtin_lanes=lambda *args, **kwargs: read_deleted_builtin_lanes(*args, **kwargs),
        read_issue_categories=lambda *args, **kwargs: read_issue_categories(*args, **kwargs),
        read_lane_colors=lambda *args, **kwargs: read_lane_colors(*args, **kwargs),
        read_lane_labels=lambda *args, **kwargs: read_lane_labels(*args, **kwargs),
        get_case_reads=lambda *args, **kwargs: get_case_reads(*args, **kwargs),
        get_quick_replies=lambda *args, **kwargs: get_quick_replies(*args, **kwargs),
        get_workspace_board_prefs=lambda *args, **kwargs: get_workspace_board_prefs(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
    )

    from api.routes.workspace.mutations import register_mutations
    (
        api_workspace_write,
        api_workspace_delete_case,
        api_workspace_cases_bulk,
    ) = register_mutations(
        app=app,
        logger=logger,
        serialize_case=lambda *args, **kwargs: server.serialize_case(*args, **kwargs),
        _normalize_case_notes=lambda *args, **kwargs: server._normalize_case_notes(*args, **kwargs),
        fleet_knowledge=lambda: server.fleet_knowledge_store,
        get_all_user_dicts=lambda *args, **kwargs: get_all_user_dicts(*args, **kwargs),
        infer_issue_category=lambda *args, **kwargs: infer_issue_category(*args, **kwargs),
        read_issue_categories=lambda *args, **kwargs: read_issue_categories(*args, **kwargs),
        remove_live_board_case=lambda *args, **kwargs: remove_live_board_case(*args, **kwargs),
        workspace_revision=lambda *args, **kwargs: workspace_revision(*args, **kwargs),
        workspace_write=lambda *args, **kwargs: workspace_write(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _workspace_actor=lambda *args, **kwargs: _workspace_actor(*args, **kwargs),
        _is_allowed_stage=lambda *args, **kwargs: _is_allowed_stage(*args, **kwargs),
        _resolve_active_agent=lambda *args, **kwargs: _resolve_active_agent(*args, **kwargs),
        _ALLOWED_PRIORITIES=_ALLOWED_PRIORITIES,
    )

    from api.routes.workspace.attachments import register_attachments
    (
        _ALLOWED_UPLOAD_EXTS,
        _read_validated_upload,
        api_workspace_attachment_upload,
        _INLINE_MIMES,
        api_workspace_attachment_file,
        api_workspace_attachment_new_version,
        api_workspace_attachment_version_file,
        api_workspace_attachments_bulk,
    ) = register_attachments(
        app=app,
        logger=logger,
        _now_iso=lambda *args, **kwargs: server._now_iso(*args, **kwargs),
        is_testing=lambda *args, **kwargs: server.is_testing(*args, **kwargs),
        workspace_attachment_lookup=lambda *args, **kwargs: workspace_attachment_lookup(*args, **kwargs),
        workspace_attachment_write=lambda *args, **kwargs: workspace_attachment_write(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _workspace_actor=lambda *args, **kwargs: _workspace_actor(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
    )

    from api.routes.workspace.realtime import register_realtime
    (
        api_workspace_realtime_ticket,
        workspace_socket,
        api_workspace_stream,
        api_workspace_version,
        api_workspace_presence,
    ) = register_realtime(
        app=app,
        sock=sock,
        _website_role=lambda *args, **kwargs: server._website_role(*args, **kwargs),
        _load_role_permissions=lambda *args, **kwargs: server._load_role_permissions(*args, **kwargs),
        get_user=lambda *args, **kwargs: get_user(*args, **kwargs),
        _bump_presence_seq=lambda *args, **kwargs: _bump_presence_seq(*args, **kwargs),
        heartbeat=lambda *args, **kwargs: heartbeat(*args, **kwargs),
        remove_session=lambda *args, **kwargs: remove_session(*args, **kwargs),
        snapshot=lambda *args, **kwargs: snapshot(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _can_view_live_activity=lambda *args, **kwargs: _can_view_live_activity(*args, **kwargs),
        _workspace_actor=lambda *args, **kwargs: _workspace_actor(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
        _workspace_board_version=lambda *args, **kwargs: _workspace_board_version(*args, **kwargs),
        _realtime_signer=lambda *args, **kwargs: _realtime_signer(*args, **kwargs),
        _BACKEND_BUILD_ID=_BACKEND_BUILD_ID,
        PRESENCE_ACTIONS=PRESENCE_ACTIONS,
    )

    from api.routes.workspace.history import register_history
    (
        api_workspace_done_export,
        api_workspace_repair_spend,
        api_workspace_proofs,
        api_workspace_history,
        api_workspace_agent_recent_actions,
    ) = register_history(
        app=app,
        logger=logger,
        _website_role=lambda *args, **kwargs: server._website_role(*args, **kwargs),
        serialize_case=lambda *args, **kwargs: server.serialize_case(*args, **kwargs),
        csv_cell=lambda *args, **kwargs: server.csv_cell(*args, **kwargs),
        load_cases=lambda *args, **kwargs: server.load_cases(*args, **kwargs),
        is_testing=lambda *args, **kwargs: server.is_testing(*args, **kwargs),
        use_default_cases=lambda: server.load_cases is server._DEFAULT_LOAD_CASES,
        get_all_user_dicts=lambda *args, **kwargs: get_all_user_dicts(*args, **kwargs),
        read_lane_labels=lambda *args, **kwargs: read_lane_labels(*args, **kwargs),
        snapshot=lambda *args, **kwargs: snapshot(*args, **kwargs),
        is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
        get_workspace_board_prefs=lambda *args, **kwargs: get_workspace_board_prefs(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _can_view_live_activity=lambda *args, **kwargs: _can_view_live_activity(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
    )

    from api.routes.workspace.lanes import register_lanes
    (
        api_workspace_order,
        api_workspace_order_reset,
        api_workspace_board_close_all,
        api_workspace_board_clear,
        api_workspace_lanes,
        api_workspace_lanes_restore,
        api_workspace_lane_manage,
        api_workspace_issue_categories,
    ) = register_lanes(
        app=app,
        add_custom_lane=lambda *args, **kwargs: add_custom_lane(*args, **kwargs),
        delete_custom_lane=lambda *args, **kwargs: delete_custom_lane(*args, **kwargs),
        read_custom_lanes=lambda *args, **kwargs: read_custom_lanes(*args, **kwargs),
        read_deleted_builtin_lanes=lambda *args, **kwargs: read_deleted_builtin_lanes(*args, **kwargs),
        read_issue_categories=lambda *args, **kwargs: read_issue_categories(*args, **kwargs),
        read_lane_colors=lambda *args, **kwargs: read_lane_colors(*args, **kwargs),
        read_lane_labels=lambda *args, **kwargs: read_lane_labels(*args, **kwargs),
        read_order=lambda *args, **kwargs: read_order(*args, **kwargs),
        rename_lane=lambda *args, **kwargs: rename_lane(*args, **kwargs),
        reset_order=lambda *args, **kwargs: reset_order(*args, **kwargs),
        restore_deleted_builtin_lanes=lambda *args, **kwargs: restore_deleted_builtin_lanes(*args, **kwargs),
        save_issue_categories=lambda *args, **kwargs: save_issue_categories(*args, **kwargs),
        save_order=lambda *args, **kwargs: save_order(*args, **kwargs),
        clear_live_board_cases=lambda *args, **kwargs: clear_live_board_cases(*args, **kwargs),
        close_all_live_board_cases=lambda *args, **kwargs: close_all_live_board_cases(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _workspace_actor=lambda *args, **kwargs: _workspace_actor(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
    )

    from api.routes.workspace.board import register_board
    (
        api_workspace_board,
    ) = register_board(
        app=app,
        serialize_case=lambda *args, **kwargs: server.serialize_case(*args, **kwargs),
        load_cases=lambda *args, **kwargs: server.load_cases(*args, **kwargs),
        use_default_cases=lambda: server.load_cases is server._DEFAULT_LOAD_CASES,
        get_all_user_dicts=lambda *args, **kwargs: get_all_user_dicts(*args, **kwargs),
        case_delete_permissions=lambda *args, **kwargs: case_delete_permissions(*args, **kwargs),
        is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
        workspace_revision=lambda *args, **kwargs: workspace_revision(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _workspace_can_manage=lambda *args, **kwargs: _workspace_can_manage(*args, **kwargs),
        _workspace_can_move=lambda *args, **kwargs: _workspace_can_move(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
        _workspace_board_version=lambda *args, **kwargs: _workspace_board_version(*args, **kwargs),
        _BACKEND_BUILD_ID=_BACKEND_BUILD_ID,
    )

    from api.routes.workspace.insights import register_insights
    (
        api_workspace_case_ai_insights,
    ) = register_insights(
        app=app,
        logger=logger,
        load_cases=lambda *args, **kwargs: server.load_cases(*args, **kwargs),
        is_history_test_case=lambda *args, **kwargs: server.is_history_test_case(*args, **kwargs),
        is_testing=lambda *args, **kwargs: server.is_testing(*args, **kwargs),
        fmt_dt=lambda *args, **kwargs: server.fmt_dt(*args, **kwargs),
        _cf_ai=lambda *args, **kwargs: server._cf_ai(*args, **kwargs),
        use_default_cases=lambda: server.load_cases is server._DEFAULT_LOAD_CASES,
        is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
    )

    from api.routes.workspace.preferences import register_preferences
    (
        api_workspace_quick_replies,
        api_workspace_read_state,
        api_workspace_preferences,
        api_workspace_shared_view,
    ) = register_preferences(
        app=app,
        get_quick_replies=lambda *args, **kwargs: get_quick_replies(*args, **kwargs),
        get_workspace_board_prefs=lambda *args, **kwargs: get_workspace_board_prefs(*args, **kwargs),
        manage_shared_workspace_view=lambda *args, **kwargs: manage_shared_workspace_view(*args, **kwargs),
        save_case_reads=lambda *args, **kwargs: save_case_reads(*args, **kwargs),
        save_quick_replies=lambda *args, **kwargs: save_quick_replies(*args, **kwargs),
        save_workspace_board_prefs=lambda *args, **kwargs: save_workspace_board_prefs(*args, **kwargs),
        _data_dir=lambda *args, **kwargs: _data_dir(*args, **kwargs),
        _can_view_live_activity=lambda *args, **kwargs: _can_view_live_activity(*args, **kwargs),
        _workspace_actor=lambda *args, **kwargs: _workspace_actor(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
        _normalize_quick_replies=lambda *args, **kwargs: _normalize_quick_replies(*args, **kwargs),
    )

    from api.routes.workspace.shops import register_shops
    (
        api_workspace_shops,
    ) = register_shops(
        app=app,
        load_cases=lambda *args, **kwargs: server.load_cases(*args, **kwargs),
        is_history_test_case=lambda *args, **kwargs: server.is_history_test_case(*args, **kwargs),
        is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
    )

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

