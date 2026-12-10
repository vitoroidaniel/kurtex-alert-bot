"""Native API application factory for isolated, read-only real-data rehearsal.

Registers the existing route implementations with explicit native repositories.
No legacy server import, Telegram polling, implicit local database initialization,
or fake authentication. Production serving and writes remain prohibited until
all existing endpoint contracts are connected.
"""
from flask import Flask, g, jsonify
from api.native_session import register_session_guard
from api.routes import native_attachments, native_team
from backend.core.app_time import chicago_now
from backend.core.chat_presentation import chat_title, strip_live_board_context
from backend.infrastructure.native_services import NativeServices
from api.routes import preferences, notifications, smart_lists, fleet_sheets, knowledge_notes, parts_catalog, ai_chats, native_workspace, shifts


def create_rehearsal_app(services, *, session_secret=None, attachment_storage=None):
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

    register_session_guard(app, services)

    def sheet_actor(*,write=False,manager=False):
        user=getattr(g,"native_actor",None)
        if not user:
            return None,(jsonify(error="Sign in required"),401)
        is_manager=user["role"] in ("developer","super_admin")
        # The native session guard rejects all preview mutations before this actor check.
        if (manager and not is_manager) or ("cases" not in g.native_pages and user["role"]!="developer"):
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
        if (write and actor["role"] not in ("developer","super_admin")) or (actor["role"] not in ("developer","super_admin")
                     and not g.native_pages.intersection(("shifts","agents","cases"))):
            return None,(jsonify(error="Access denied."),403)
        return actor,None

    def shift_name(state):
        return ", ".join(s["name"] for s in state["active_shifts"]) if state["active_shifts"] else (
            "Off Hours" if state["has_configured_shifts"] else "No Shifts Configured")

    shifts.register(app,shift_actor,lambda actor:shifts_payload(actor,services.roster,shift_name=shift_name),
                    chicago_now,repository=services.roster)
    native_workspace.register(app,services)
    native_team.register(app,services)

    def attachment_actor(*,write=False):
        actor=g.native_actor
        if "cases" not in g.native_pages and actor["role"]!="developer":
            return None,(jsonify(error="Access denied."),403)
        return actor,None

    native_attachments.register(app,cases=services.cases,attachments=services.attachments,
        storage=attachment_storage,actor_read=attachment_actor,actor_write=lambda:attachment_actor(write=True))

    @app.get("/health/live")
    def health():
        return jsonify(role="native-read-rehearsal",application_ready=False)

    @app.after_request
    def private_response(response):
        response.headers["Cache-Control"]="private, no-store"
        response.headers["X-Content-Type-Options"]="nosniff"
        return response

    return app
