"""Native Live Board case routes backed by PostgreSQL."""
import os
import hmac
import re
from api.routes import native_board_management
from flask import g, jsonify, request, session
from backend.core.board_lane_rules import BUILTIN_STAGES
from backend.core.note_presentation import normalize_case_notes
from backend.core.quick_reply_rules import normalize_quick_replies
from api.routes import case_detail, reports, report_pdf, workspace_mutations
from api.routes.native_common import agents,case_tags
from backend.core.board_presentation import _agent_key, summarize_board_case
from backend.core.app_time import chicago_now, month_start_str, today_str, valid_date, week_start_str, utc_now
from backend.core.case_presentation import case_local_date, fmt_dt, fmt_secs, serialize_case, telegram_media_metadata
from backend.core.case_snapshot import DataUnavailable, normalize
from backend.core.issue_categories import DEFAULT_ISSUE_CATEGORIES, _sanitize_issue_categories, infer_issue_category
from backend.infrastructure.postgres_workspace import workspace_can_edit, workspace_revision
from backend.infrastructure.postgres_board_configuration import OrderConflict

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

def category_resolver(services):
    record=services.documents.issue_categories()
    configured=_sanitize_issue_categories(record["value"]) if record else list(DEFAULT_ISSUE_CATEGORIES)
    def resolve(case):
        raw=str(case.get("issue_category") or "").strip()
        source=str(case.get("issue_category_source") or "").strip().lower()
        if raw:return raw,source if source in ("ai","manual") else "manual"
        inferred=infer_issue_category(case,configured)
        return inferred,"ai" if inferred else ""
    return resolve


def register(app,services):
    def categories():
        record=services.documents.issue_categories()
        return _sanitize_issue_categories(record["value"]) if record else list(DEFAULT_ISSUE_CATEGORIES)

    _,agent_person=agents(services)

    def case_serializer(actor):
        resolve=category_resolver(services)
        return lambda case:serialize_case(case,resolve_category=resolve,can_reassign=lambda c:can_move(c,actor),logger=app.logger,agent_person=agent_person)

    def field_changes(case_id,version,viewer_id,can_view_history):
        from backend.storage import case_versions,db
        with db.read_conn() as conn:
            return case_versions.read(conn,case_id,version,viewer_id,can_view_history)

    def actor_lookup():
        actor=getattr(g,"native_actor",None)
        if not actor:
            return None,(jsonify(error="Please sign in again."),401)
        if "cases" not in g.native_pages:
            return None,(jsonify(error="You do not have access to cases."),403)
        token=session.get("workspace_csrf","")
        if not getattr(g,"mobile_authenticated",False) and (not isinstance(token,str) or not token or not hmac.compare_digest(token,request.headers.get("X-Workspace-CSRF",""))):
            return None,(jsonify(error="Reload the page before updating reports."),403)
        return actor,None

    # Both the read-only preview and writable isolated fixture use this
    # repository. The preview's transaction provider still forbids all writes.
    configuration = services.board_configuration

    def read_actor():
        actor = getattr(g, "native_actor", None)
        if not actor:
            return None, (jsonify(error="Please sign in again."), 401)
        if "cases" not in g.native_pages:
            return None, (jsonify(error="Access denied."), 403)
        return actor, None

    @app.route("/api/workspace/expense-types",methods=["GET","POST","PUT","PATCH","DELETE"])
    def api_native_workspace_expense_types():
        from backend.core.expense_options import MANAGERS
        actor,error=read_actor() if request.method=="GET" else actor_lookup()
        if error:return error
        try:
            options=configuration.expense_types() if request.method=="GET" else configuration.change_expense_types(
                request.method,request.get_json(silent=True),actor)
            return jsonify(ok=True,expense_types=options,can_manage=actor["role"] in MANAGERS)
        except PermissionError as exc:
            return jsonify(error=str(exc)),403
        except ValueError as exc:
            return jsonify(error=str(exc)),400

    def expense_options_for_case(case_id):
        options=configuration.expense_types()
        if case_id:
            case,ambiguous=lookup_case(case_id)
            if case and not ambiguous:
                options.extend(item["type"] for item in case.get("expenses") or []
                               if isinstance(item,dict) and isinstance(item.get("type"),str))
        return options

    @app.get("/api/workspace/agents")
    def api_native_workspace_agents():
        actor, error = read_actor()
        if error:
            return error
        users = services.roster.get_all_user_dicts()
        shift = services.roster.get_on_shift_state()
        on_duty = {str(uid) for uid in shift.get("on_duty_user_ids", [])}
        active_shifts = []
        names = {}
        for item in shift.get("active_shifts", []):
            active_shifts.append({key: str(item.get(key) or "") for key in ("id", "name", "start_time", "end_time")})
            for uid in item.get("user_ids", []):
                if item.get("name"):
                    names.setdefault(str(uid), []).append(str(item["name"]))
        agents = []
        for user in users:
            raw_role = user.get("role")
            if raw_role not in ("agent", "super_admin", "developer", "manager", "admin") or not user.get("name"):
                continue
            uid = str(user["id"])
            agents.append({
                "id": user["id"], "name": user["name"], "username": user.get("username", ""),
                "role": "super_admin" if raw_role in ("manager", "admin") else raw_role,
                "photo_url": str(user.get("photo_url") or "").strip() or (f"/api/avatar/{uid}" if uid.isascii() and uid.isdecimal() else ""),
                "on_duty": uid in on_duty, "shift_managed": raw_role in ("agent", "super_admin"),
                "shift_names": names.get(uid, []),
            })
        agents.sort(key=lambda a: a["name"].casefold())
        board = configuration.snapshot()
        return jsonify(
            agents=agents, has_configured_shifts=bool(shift.get("has_configured_shifts")),
            using_shift_fallback=bool(shift.get("using_fallback", True)), active_shifts=active_shifts,
            current_user_id=actor["id"], current_user_name=actor.get("name") or actor.get("first_name") or actor.get("username") or "",
            current_user_role=actor["role"], can_reassign_any=actor["role"] in ("developer", "super_admin"),
            case_reads=services.accounts.get_case_reads(actor["id"]),
            quick_replies=services.accounts.get_quick_replies(actor["id"]),
            workspace_prefs=services.accounts.get_workspace_board_prefs(actor["id"]),
            **{key: value for key, value in board.items() if key != "order"},
        )

    @app.route("/api/workspace/order", methods=["GET", "PUT"])
    def api_native_workspace_order():
        actor, error = read_actor() if request.method == "GET" else actor_lookup()
        if error:
            return error
        if request.method == "GET":
            return jsonify(configuration.snapshot())
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Provide a card order."), 400
        try:
            result = configuration.save_order(data.get("group"), data.get("ids"), data.get("version"), actor=actor)
            return jsonify(order=result)
        except OrderConflict as exc:
            return jsonify(error=str(exc), order=configuration.snapshot()["order"]), 409
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @app.post("/api/workspace/order/reset")
    def api_native_workspace_order_reset():
        actor, error = actor_lookup()
        if error:
            return error
        try:
            return jsonify(ok=True, order=configuration.reset_order(actor=actor))
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403

    def mutate_lane(method, lane_id=None):
        actor, error = actor_lookup()
        if error:
            return error
        data = request.get_json(silent=True)
        if data is None:
            data = {}
        if not isinstance(data,dict):
            return jsonify(error="Invalid lane payload."),400
        if lane_id is not None:
            data = {**data,"lane_id":lane_id}
        try:
            return jsonify(ok=True, **configuration.change_lane(method,data,actor=actor)), 201 if method=="POST" else 200
        except PermissionError as exc:
            return jsonify(error=str(exc)),403
        except LookupError as exc:
            return jsonify(error=str(exc)),404
        except ValueError as exc:
            return jsonify(error=str(exc)),400

    @app.route("/api/workspace/lanes", methods=["GET","POST","PATCH","DELETE"])
    def api_native_workspace_lanes():
        if request.method!="GET":
            return mutate_lane(request.method)
        actor, error = read_actor()
        if error:
            return error
        data = configuration.snapshot()
        return jsonify(ok=True, lanes=data["custom_lanes"], deleted_builtin_lanes=data["deleted_builtin_lanes"],
                       lane_labels=data["lane_labels"], lane_colors=data["lane_colors"])

    @app.post("/api/workspace/lanes/restore")
    def api_native_workspace_lanes_restore():
        return mutate_lane("RESTORE")

    @app.route("/api/workspace/lanes/<path:lane_id>", methods=["PATCH","DELETE"])
    def api_native_workspace_lane_manage(lane_id):
        return mutate_lane(request.method,lane_id)

    @app.route("/api/workspace/categories", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def api_native_workspace_categories():
        actor, error = read_actor() if request.method == "GET" else actor_lookup()
        if error:
            return error
        if request.method == "GET":
            return jsonify(ok=True, categories=configuration.snapshot()["issue_categories"],
                           can_manage=actor["role"] in ("developer", "super_admin"))
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Invalid category payload."), 400
        try:
            return jsonify(ok=True, categories=configuration.change_categories(request.method, data, actor=actor))
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @app.route("/api/workspace/quick-replies", methods=["GET", "PUT"])
    def api_native_workspace_quick_replies():
        actor, error = read_actor() if request.method == "GET" else actor_lookup()
        if error:
            return error
        if request.method == "GET":
            return jsonify(ok=True, quick_replies=services.accounts.get_quick_replies(actor["id"]))
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Invalid quick replies payload."), 400
        try:
            cleaned = None if data.get("reset") is True else normalize_quick_replies(data.get("quick_replies"))
            saved = services.accounts.save_quick_replies(actor["id"], cleaned)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True, quick_replies=saved)

    @app.route("/api/workspace/preferences", methods=["GET", "PUT"])
    def api_native_workspace_preferences():
        actor, error = read_actor() if request.method == "GET" else actor_lookup()
        if error:
            return error
        if request.method == "GET":
            return jsonify(ok=True, preferences=services.accounts.get_workspace_board_prefs(actor["id"]))
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Invalid workspace preferences payload."), 400
        try:
            saved = services.accounts.save_workspace_board_prefs(actor["id"], data, owner_name=str(actor.get("name") or ""))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True, preferences=saved)

    @app.route("/api/workspace/shared-views/<view_id>", methods=["PUT", "DELETE"])
    def api_native_workspace_shared_view(view_id):
        actor, error = actor_lookup()
        if error:
            return error
        deleting = request.method == "DELETE"
        data = None if deleting else request.get_json(silent=True)
        if not deleting and not isinstance(data, dict):
            return jsonify(error="Invalid shared view payload."), 400
        status, views = services.accounts.manage_shared_workspace_view(
            view_id, actor_id=str(actor["id"]), is_manager=actor["role"] in ("developer", "super_admin"),
            delete=deleting, updates=data)
        if status == "not_found":
            return jsonify(error="Shared filter not found."), 404
        if status == "forbidden":
            return jsonify(error="Only the filter creator or a manager/developer can modify this shared filter."), 403
        if status == "invalid":
            return jsonify(error="Invalid shared filter details."), 400
        return jsonify(ok=True, shared_views=views, preferences=services.accounts.get_workspace_board_prefs(actor["id"]))

    @app.post("/api/workspace/read-state")
    def api_native_workspace_read_state():
        actor, error = actor_lookup()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Invalid read state payload."), 400
        raw = data.get("reads")
        if not isinstance(raw, dict):
            raw = {str(data["case_id"]): data.get("seen_at")} if data.get("case_id") else {}
        now = utc_now().isoformat()
        updates = {}
        for cid, ts in list(raw.items())[:300]:
            key = str(cid or "").strip()[:120]
            if key:
                updates[key] = str(ts or "").strip()[:64] or now
        if not updates:
            return jsonify(error="Choose at least one case to mark as read."), 400
        return jsonify(ok=True, case_reads=services.accounts.save_case_reads(actor["id"], updates))

    def allowed_stage(value):
        return str(value or "").strip() in configuration.allowed_stages()

    def active_agent(uid):
        if not str(uid).isascii() or not str(uid).isdecimal():
            return None
        user=services.roster.get_user(int(uid))
        return {**user,"id":int(uid)} if user and user.get("role") in ("agent","super_admin","developer","manager","admin") else None

    native_board_management.register(app,services,actor_lookup,read_actor,active_agent)

    def role(value):
        return "super_admin" if value in ("manager","admin") else value

    def lookup_case(case_id):
        case, ambiguous = services.cases.get_case_or_prefix(case_id)
        return normalize(case) if case else None, ambiguous

    def normalize_notes(notes):
        return normalize_case_notes(notes, services.roster.get_all_user_dicts(), role)

    case_detail.register_with_lookup(
        app, app.logger, DataUnavailable, lookup_case=lookup_case,
        viewer=lambda: g.native_actor, serialize_case=lambda case: case_serializer(g.native_actor)(case),
        viewer_role=lambda actor: actor["role"], intelligence_tags=lambda case: case_tags(app,services)().get(str(case["id"]), []),
        format_date=fmt_dt, format_duration=fmt_secs, issue_categories=categories, expense_types=configuration.expense_types,
        can_move=can_move, telegram_media=telegram_media_metadata, normalize_notes=normalize_notes,
        can_manage=can_manage, delete_permissions=lambda case, _role: delete_permissions(case, g.native_actor),
        can_edit=workspace_can_edit, revision=workspace_revision, field_changes=field_changes,
    )

    def csv_cell(value):
        text=str(value if value is not None else "")
        return "'"+text if text.lstrip().startswith(("=","+","-","@")) or text.startswith(("\t","\r","\n")) else text
    compute,_,_,_=reports.register(
        app,app.logger,DataUnavailable,services.cases.report_candidates,valid_date,reports.top_units_for,csv_cell,
        today_str,week_start_str,month_start_str,case_local_date,fmt_secs,
        lambda case:case_serializer(g.native_actor)(case),chicago_now,lambda:False,lambda *a,**k:None,
        load_report_cases=services.cases.report_candidates,export_cases=services.cases.export_cases,viewer=lambda:g.native_actor,agent_person=agent_person)
    report_pdf.register(app,app.logger,DataUnavailable,compute,chicago_now)

    @app.before_request
    def report_permissions():
        if request.endpoint in ("api_report","api_report_ai_draft","api_report_pdf","api_export"):
            if "cases" not in g.native_pages:return jsonify(error="Page access denied."),403
            if request.endpoint=="api_export" and g.native_actor["role"] not in ("developer","super_admin"):
                return jsonify(error="Manager access required for full export."),403

    workspace_mutations.register(app,app.logger,actor_lookup=actor_lookup,
        issue_categories=categories,expense_options=expense_options_for_case,allowed_stage=allowed_stage,
        users=services.roster.get_all_user_dicts,resolve_active_agent=active_agent,
        serialize_case=lambda case:case_serializer(g.native_actor)(case),
        normalize_notes=normalize_notes,
        workspace_revision=workspace_revision,write_case=services.workspace.write,undo_case=services.workspace.undo)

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
        serialize=case_serializer(actor)
        key="upserted" if data.get("delta") else "cases"
        data[key]=[summarize_board_case(c,roster,actor=actor,serialize_case=serialize,
                   can_manage=can_manage,can_move=can_move,can_edit=workspace_can_edit,
                   delete_permissions=delete_permissions,revision=workspace_revision) for c in data[key]]
        return jsonify(data)
