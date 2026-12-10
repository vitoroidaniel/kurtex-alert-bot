"""Native API application factory for isolated, read-only real-data rehearsal.

Registers the existing route implementations with explicit native repositories.
No legacy server import, Telegram polling, implicit local database initialization,
or fake authentication. Production serving and writes remain prohibited until
all existing endpoint contracts are connected.
"""
import hashlib
import time
from flask import Flask, g, jsonify, request, session
from psycopg import sql
from backend.core.app_time import chicago_now
from backend.core.chat_presentation import chat_title, strip_live_board_context
from backend.infrastructure.native_services import NativeServices
from api.routes import preferences, notifications, smart_lists, fleet_sheets, knowledge_notes, parts_catalog, ai_chats, native_workspace, shifts


def create_rehearsal_app(services, *, session_secret=None):
    if not isinstance(services,NativeServices):
        raise TypeError("Native application services required")
    # Independent of legacy application startup. No generated signing keys.
    app=Flask(__name__,static_folder=None)
    if session_secret is not None:
        if not isinstance(session_secret,str) or len(session_secret)<32:
            raise ValueError("Existing session signing key required")
        app.secret_key=session_secret
    app.config.update(MAX_CONTENT_LENGTH=82*1024*1024,SESSION_COOKIE_SECURE=True,
                      SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE="Lax")
    app.extensions["kurtex_native_services"]=services

    @app.before_request
    def validate():
        if request.endpoint in ("health","preview_infrastructure","preview_not_ready"):
            return None
        if request.method not in ("GET","HEAD","OPTIONS"):
            return jsonify(error="Native rehearsal is read-only"),503
        if not app.secret_key:
            return jsonify(error="Native rehearsal is not configured to accept sessions"),503
        user=session.get("user") or {}
        token=session.get("web_session_id")
        if not isinstance(user,dict) or not str(user.get("id","")).isdigit() or not isinstance(token,str) or not token:
            return jsonify(error="Sign in required"),401
        uid=int(user["id"])
        # Deliberately do not touch session last-seen or extend its lifetime.
        with services.security.pg.transaction(read_only=True) as conn:
            active=conn.execute(sql.SQL("SELECT 1 FROM {} WHERE id=%s AND uid=%s AND revoked=0 AND expires>%s")
                                .format(services.security.sessions),(hashlib.sha256(token.encode()).hexdigest(),uid,int(time.time()))).fetchone()
        if not active:
            return jsonify(error="Session expired"),401
        stored=services.roster.get_user(uid)
        if not stored:
            return jsonify(error="Access denied"),403
        role=stored.get("role")
        if role in ("manager","admin"):
            role="super_admin"
        if role not in ("agent","super_admin","developer"):
            return jsonify(error="Access denied"),403
        g.native_actor={**stored,"id":uid,"role":role}
        g.native_pages=set(services.permissions.load().get(role,()))
        endpoint=request.endpoint or ""
        required=("parts_manual" if endpoint.startswith("api_parts_") else
                  "cases" if endpoint in ("api_case_detail", "api_report") or endpoint.startswith(("api_smart_","fleet_sheets.")) else
                  "kurtex_intelligence" if endpoint.startswith("api_knowledge_") else
                  "ai_assistant" if endpoint.startswith("api_ai_") or endpoint=="api_video_transcript" else None)
        if required and required not in g.native_pages and role!="developer":
            return jsonify(error="Page access denied"),403

    def sheet_actor(*,write=False,manager=False):
        user=getattr(g,"native_actor",None)
        if not user:
            return None,(jsonify(error="Sign in required"),401)
        is_manager=user["role"] in ("developer","super_admin")
        if write or (manager and not is_manager) or ("cases" not in g.native_pages and user["role"]!="developer"):
            return None,(jsonify(error="Access denied"),403)
        return {"id":str(user["id"]),"manager":is_manager,"name":user.get("name") or str(user["id"])},None

    def unavailable(*args,**kwargs):
        raise RuntimeError("External AI or legacy storage is unavailable during native rehearsal")

    preferences.register(app,repository=services.accounts)
    notifications.register(app,None,lambda:str(g.native_actor["id"]),lambda:g.native_actor["role"]=="developer",repository=services.accounts)
    smart_lists.register(app,sheet_actor,repository=services.smart_lists,user_lookup=services.roster.get_user)
    fleet_sheets.register(app,sheet_actor,repository=services.fleet_sheets,user_list=services.roster.get_all_user_dicts)
    knowledge_notes.register(app,unavailable,unavailable,chicago_now,document_factory=services.document)
    parts_catalog.register(app,app.logger,lambda _user:g.native_actor["role"],unavailable,lambda:False,
                           **services.parts.catalog_dependencies())

    ai_chats.register(app,app.logger,lambda fn:fn,
        lambda:services.chats.read(str(g.native_actor["id"])),unavailable,chat_title,
        lambda:chicago_now().isoformat(timespec="seconds"),strip_live_board_context,
        lambda:services.document("ai-maintenance-knowledge",list).read(),
        unavailable,lambda:services.chats,lambda:False,lambda:"",
        lambda:g.native_actor["role"]=="developer",unavailable)

    from backend.core.shift_presentation import shifts_payload

    def shift_actor(*,write=False):
        actor=g.native_actor
        if write or (actor["role"] not in ("developer","super_admin")
                     and not g.native_pages.intersection(("shifts","agents","cases"))):
            return None,(jsonify(error="Access denied."),403)
        return actor,None

    def shift_name(state):
        return ", ".join(s["name"] for s in state["active_shifts"]) if state["active_shifts"] else (
            "Off Hours" if state["has_configured_shifts"] else "No Shifts Configured")

    shifts.register(app,shift_actor,lambda actor:shifts_payload(actor,services.roster,shift_name=shift_name),
                    chicago_now,repository=services.roster)
    native_workspace.register(app,services)

    @app.get("/health/live")
    def health():
        return jsonify(role="native-read-rehearsal",application_ready=False)

    @app.after_request
    def private_response(response):
        response.headers["Cache-Control"]="private, no-store"
        response.headers["X-Content-Type-Options"]="nosniff"
        return response

    return app
