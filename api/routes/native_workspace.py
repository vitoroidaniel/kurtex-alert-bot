"""Native Live Board read API using a consistent PostgreSQL event snapshot."""
import os
from flask import g, jsonify, request
from backend.core.board_presentation import _agent_key, summarize_board_case
from backend.core.case_presentation import serialize_case
from backend.core.issue_categories import DEFAULT_ISSUE_CATEGORIES, _sanitize_issue_categories, infer_issue_category
from backend.infrastructure.postgres_workspace import workspace_can_edit, workspace_revision

def can_manage(case,actor):
    role=actor["role"]
    if (case.get("is_test") or case.get("is_testing")) and role!="developer":
        return False
    assigned=str(case.get("agent_id") or "").strip().lower()
    return role in ("developer","super_admin") or assigned in ("","none","unassigned","0") or assigned==str(actor["id"])

def can_move(case,actor):
    if (case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer":
        return False
    if case.get("status") not in ("open","assigned","reported") or case.get("closed_at"):
        return can_manage(case,actor)
    return bool(actor["id"]) and actor["role"] in ("developer","super_admin","agent")

def delete_permissions(case,actor):
    role=actor["role"]
    if (case.get("is_test") or case.get("is_testing")) and role!="developer":
        return False,False
    return role in ("developer","super_admin","agent"),role in ("developer","super_admin")

def register(app,services):
    @app.get("/api/workspace/board")
    def api_native_workspace_board():
        if "cases" not in g.native_pages:
            return jsonify(error="Access denied."),403
        actor=g.native_actor
        raw_cursor=request.args.get("cursor","")
        cursor=int(raw_cursor) if raw_cursor.isascii() and raw_cursor.isdecimal() and len(raw_cursor)<=18 else None
        data=services.cases.board_snapshot(actor["id"],actor["role"],since=request.args.get("since","")[:64],cursor=cursor)
        data["build_id"]=(os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "native-rehearsal")[:12]
        if data["unchanged"]:
            return jsonify(data)
        roster={_agent_key(u["id"]):u for u in services.roster.get_all_user_dicts()}
        record=services.documents.get("workspace_issue_categories_v1")
        categories=_sanitize_issue_categories(record["value"]) if record else list(DEFAULT_ISSUE_CATEGORIES)
        def resolve(case):
            raw=str(case.get("issue_category") or "").strip()
            source=str(case.get("issue_category_source") or "").strip().lower()
            if raw:
                return raw,source if source in ("ai","manual") else "manual"
            inferred=infer_issue_category(case,categories)
            return inferred,"ai" if inferred else ""
        def serialize(case):
            return serialize_case(case,resolve_category=resolve,can_reassign=lambda c:can_move(c,actor),logger=app.logger)
        key="upserted" if data.get("delta") else "cases"
        data[key]=[summarize_board_case(c,roster,actor=actor,serialize_case=serialize,
                   can_manage=can_manage,can_move=can_move,can_edit=workspace_can_edit,
                   delete_permissions=delete_permissions,revision=workspace_revision) for c in data[key]]
        return jsonify(data)
