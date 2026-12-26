"""Native API application factory for isolated, read-only real-data rehearsal.

Registers the existing route implementations with explicit native repositories.
No legacy server import, Telegram polling, implicit local database initialization,
or fake authentication. Production serving and writes remain prohibited until
all existing endpoint contracts are connected.
"""
from flask import Flask, g, jsonify, request, send_file
from pathlib import Path
from api.native_session import register_session_guard
from api.routes import native_attachments, native_team, parts_import, native_support
from api import native_chat,native_stores
from api.routes import native_ai
from api.native_login import register_native_login
from api.routes import native_queries,native_security,native_knowledge
from api.routes import native_realtime,native_telegram,native_developer,native_remaining
from backend.core.app_time import chicago_now
from backend.infrastructure.native_services import NativeServices, ReadOnlyTransactions
from api.routes import preferences, notifications, smart_lists, fleet_sheets, knowledge_notes, parts_catalog, parts_intelligence, native_workspace, shifts


def create_rehearsal_app(services, *, session_secret=None, attachment_storage=None, presence=None):
    if not isinstance(services,NativeServices) or not isinstance(services.cases.pg,ReadOnlyTransactions):
        raise RuntimeError("Read-only repository composition required for retained preview")
    return _create_app(services,session_secret=session_secret,attachment_storage=attachment_storage,presence=presence)


def create_validation_app(services, *, session_secret, bot_token, render_login, test_writes=(), attachment_storage=None, presence=None, ai_provider=None, telegram_provider=None, telegram_queue=None, support_files=None, knowledge_files=None, part_search=None, bot_health=None):
    from backend.infrastructure.validation_probe import settings
    settings()
    if not isinstance(services,NativeServices) or isinstance(services.cases.pg,ReadOnlyTransactions):
        raise RuntimeError("Writable validation composition required")
    # Revalidate the actual provider before exposing any write route.
    from urllib.parse import urlsplit
    url,_,_=settings()
    pg=services.cases.pg
    if getattr(getattr(pg,"pool",None),"conninfo",None)!=url:
        raise RuntimeError("Only the isolated validation connection is accepted")
    with pg.transaction(read_only=True) as conn:
        name=conn.execute("SELECT current_database() AS name").fetchone()["name"]
        if name.startswith(("kurtex_live_","kurtex_rehearsal_")) or name!=urlsplit(url).path.lstrip("/"):
            raise RuntimeError("Retained and live databases cannot accept validation writes")
    return _create_app(services,session_secret=session_secret,attachment_storage=attachment_storage,presence=presence,
                       test_writes=test_writes,login=(bot_token,render_login),ai_provider=ai_provider,telegram_provider=telegram_provider,telegram_queue=telegram_queue,support_files=support_files,knowledge_files=knowledge_files,part_search=part_search,bot_health=bot_health)


def create_production_app(pg, *, import_id, manifest, release_sha, session_secret, bot_token, render_login,
                          media, attachment_storage, presence, ai_provider, telegram_provider,
                          support_files, knowledge_files, part_search, bot_health, readiness_probe):
    """Construct the writable WSGI application only after final acceptance.
    
    No test-mode authentication, fallback database, implicit provider, or automatic
    promotion. The release runner must supply verified external adapters.
    """
    from backend.core.role_policy import ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES
    from backend.infrastructure.native_release_gate import verify_release,verify_route_contracts
    import os
    if os.environ.get("KURTEX_RUNTIME")!="native-api-production" or os.environ.get("RAILWAY_SERVICE_NAME")!="kurtex-api":
        raise RuntimeError("Explicit independent production API role required.")
    if not isinstance(session_secret,str) or len(session_secret)<32 or not isinstance(bot_token,str) or not bot_token:
        raise RuntimeError("Existing session signing key and Telegram verification token required.")
    required=((media,("put_blob","read_blob")),(attachment_storage,("put_verified","signed_read","signed_upload","staged_bytes","direct_enabled")),
              (presence,("heartbeat","issue_ticket","consume_ticket","cursor")),(ai_provider,("configured","_cf_ai")),
              (telegram_provider,("download","avatar","get_me")),(support_files,("read","put")),(knowledge_files,("read","keep","drop")))
    if any(obj is None or any(not callable(getattr(obj,k,None)) for k in methods) for obj,methods in required):
        raise RuntimeError("Native production providers are incomplete.")
    if not all(callable(x) for x in (render_login,part_search,bot_health,readiness_probe)) or not ai_provider.configured():
        raise RuntimeError("Native production provider configuration is incomplete.")
    writes=verify_release(pg,import_id,manifest,release_sha)
    services=NativeServices._compose(pg,import_id,media,ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES,presence)
    app=_create_app(services,session_secret=session_secret,attachment_storage=attachment_storage,presence=presence,
        test_writes=writes,login=(bot_token,render_login),ai_provider=ai_provider,telegram_provider=telegram_provider,
        support_files=support_files,knowledge_files=knowledge_files,part_search=part_search,bot_health=bot_health,production=True)
    verify_route_contracts(app,writes)
    def ready():
        try:
            with pg.transaction(read_only=True) as conn:
                conn.execute("SELECT 1").fetchone()
            return readiness_probe() is True
        except Exception:
            return False
    if not ready():
        raise RuntimeError("Production dependency readiness failed.")
    app.add_url_rule("/health/ready","native_production_ready",
        lambda: (jsonify(application_ready=ok,role="native-api-production"),200 if ok else 503)
        if (ok:=ready()) is not None else (jsonify(application_ready=False),503),methods=["GET"])
    return app


def _create_app(services, *, session_secret=None, attachment_storage=None, presence=None, test_writes=(), login=None, ai_provider=None, telegram_provider=None, telegram_queue=None, support_files=None, knowledge_files=None, part_search=None, bot_health=None, production=False):
    if not isinstance(services,NativeServices):
        raise TypeError("Native application services required")
    # Independent of legacy application startup. No generated signing keys.
    root=Path(__file__).resolve().parents[1]
    app=Flask(__name__,static_folder=str(root/'static') if production else None,template_folder=str(root/'templates'))
    if session_secret is not None:
        if not isinstance(session_secret,str) or len(session_secret)<32:
            raise ValueError("Existing session signing key required")
        app.secret_key=session_secret
    app.config.update(MAX_CONTENT_LENGTH=82*1024*1024,SESSION_COOKIE_SECURE=True,
                      SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE="Lax")
    from backend.infrastructure.maintenance import register_api_gate
    register_api_gate(app)
    app.extensions["kurtex_native_services"]=services
    native_stores.bind(app,services)

    if production and (login is None or isinstance(services.cases.pg,ReadOnlyTransactions)):
        raise RuntimeError('Production requires writable native services and real login.')
    app.config['NATIVE_PRODUCTION']=production
    if login is not None and not production:app.config['TESTING']=True
    register_session_guard(app, services,test_writes=test_writes,test_auth=login is not None)
    if login is not None:register_native_login(app,services,bot_token=login[0],render_login=login[1])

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
    fleet_sheets.register(app,sheet_actor,repository=services.fleet_sheets,user_list=services.roster.get_all_user_dicts,lookup=services.roster.get_user)
    knowledge_notes.register(app,unavailable,unavailable,chicago_now,document_factory=services.document)
    if ai_provider is not None and login is None:
        raise RuntimeError("AI provider requires isolated writable validation")
    configured=lambda:ai_provider is not None and ai_provider.configured()
    def ai_call(*args,**kwargs):
        if not configured():return unavailable(*args,**kwargs)
        return ai_provider._cf_ai(*args,**kwargs)
    parts_catalog.register(app,app.logger,lambda _user:g.native_actor["role"],ai_call,configured,
                           **services.parts.catalog_dependencies())
    parts_intelligence.register(app,app.logger,lambda _user:g.native_actor["role"],lambda _user:g.native_actor["role"] in ("developer","super_admin"),
                                **services.parts.intelligence_dependencies())
    model=lambda:ai_provider.model if configured() else ""
    native_chat.register(app,services.chats,lambda:services.document("ai-maintenance-knowledge",list).read(),configured=configured,model=model)
    native_ai.register(app,services,ai_provider)
    native_knowledge.register(app,services,ai_call,files=knowledge_files)
    # Native import requests only enqueue durable jobs. External enrichment is
    # performed by a separately configured worker, never by the API process.
    from backend.core.case_snapshot import normalize
    def history_test(case):
        return bool(case.get("is_test") or case.get("is_testing") or normalize(case).get("is_test"))
    parts_import.register(app,app.logger,lambda _user:g.native_actor["role"],ai_call,configured,
        services.cases.report_candidates,history_test,lambda name:str(name).strip().casefold() in ("test","testing"),
        **services.parts.import_dependencies(services.smart_lists,services.fleet_sheets))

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
    native_queries.register(app,services,ai_provider._cf_ai if configured() else unavailable)

    @app.get("/")
    def native_index():
        # The independent API is private. Do not redirect from untrusted input.
        return jsonify(service="kurtex-bot-api",status="running",application_ready=False)
    native_realtime.register(app,services,presence)
    native_team.register(app,services)
    native_security.register(app,services)
    native_support.register(app,services,support_files=support_files,telegram=telegram_provider,ai_configured=configured,ai_call=ai_call)
    native_developer.register(app,services,bot_health=bot_health)
    native_telegram.register(app,services,provider=telegram_provider)
    native_remaining.register(app,services,ai=ai_provider,telegram=telegram_provider,part_search=part_search,bot_health=bot_health)

    def attachment_actor(*,write=False):
        actor=g.native_actor
        if "cases" not in g.native_pages and actor["role"]!="developer":
            return None,(jsonify(error="Access denied."),403)
        return actor,None

    native_attachments.register(app,cases=services.cases,attachments=services.attachments,
        storage=attachment_storage,actor_read=attachment_actor,actor_write=lambda:attachment_actor(write=True))

    @app.get("/favicon.ico")
    def api_favicon():
        # Browsers ask for it on the login page, before anybody has signed in.
        return send_file(root/"static"/"images"/"kurtex-logo.png",mimetype="image/png",max_age=86400)

    @app.get("/health/live")
    def health():
        return jsonify(role="native-api-production" if production else "native-read-rehearsal",application_ready=False)

    @app.after_request
    def private_response(response):
        # Pictures and scripts of the login page hold nothing private.
        if request.endpoint not in ("static","api_favicon"):response.headers["Cache-Control"]="private, no-store"
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["X-Frame-Options"]="DENY"
        response.headers["Referrer-Policy"]="no-referrer"
        if production:response.headers["Strict-Transport-Security"]="max-age=31536000"
        return response

    return app
