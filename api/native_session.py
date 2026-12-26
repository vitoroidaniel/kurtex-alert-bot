"""Native session and page authorization, shared by isolated HTTP rehearsals.

The default is read-only. The private preview never opts into mutations.
An explicit endpoint/method allowlist permits only tested writes in the
isolated HTTP harness; it is not a production activation mechanism.
"""
import hmac
import hashlib
import re
from flask import g, jsonify, request, session
from api.native_request_limits import check_request_limit

SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))
PUBLIC_HEALTH = frozenset(("health", "preview_infrastructure", "preview_not_ready", "native_index", "native_production_ready", "static", "api_favicon"))


AUTH_REHEARSAL = frozenset((
    ("GET", "native_login"), ("GET", "web_start"), ("POST", "exchange"),
    ("POST", "telegram_auth"), ("POST", "account_code_login"), ("POST", "remembered_account_login"),
    ("POST", "forget_accounts"), ("POST", "forget_account"), ("GET", "logout"),
    ("GET", "mobile_login_start"), ("POST", "mobile_token_exchange"),
))


def register_session_guard(app, services, *, test_writes=(), test_auth=False):
    allowed = frozenset(test_writes)
    if (allowed or test_auth) and not (app.testing or app.config.get('NATIVE_PRODUCTION') is True):
        raise RuntimeError("Native write rehearsal requires a testing application")

    if test_auth:
        from flask.sessions import SecureCookieSessionInterface
        class BearerSessionInterface(SecureCookieSessionInterface):
            def save_session(self,app,state,response):
                # A mobile access token must never turn into a browser session.
                if getattr(g,"native_bearer_request",False):return
                super().save_session(app,state,response)
        app.session_interface=BearerSessionInterface()

    @app.before_request
    def validate_native_session():
        endpoint = request.endpoint or ""
        if endpoint in PUBLIC_HEALTH:
            return None
        if endpoint=="native_workspace_socket" and (app.testing or app.config.get("NATIVE_PRODUCTION") is True):
            # Socket performs one-time ticket and session verification itself.
            return None
        if test_auth and endpoint=="telegram_auth" and request.method!="POST":
            return jsonify(error="Use the Telegram sign-in form."),405
        if test_auth and (request.method, endpoint) in AUTH_REHEARSAL:
            # Login routes verify form CSRF or PKCE themselves. They are never
            # exposed by the read-only preview.
            return None
        writing = request.method not in SAFE_METHODS
        if writing and (request.method, endpoint) not in allowed and not (test_auth and endpoint=="mobile_logout"):
            return jsonify(error="Native write contract not enabled"), 503
        if not app.secret_key:
            return jsonify(error="Native rehearsal is not configured to accept sessions"), 503
        authorization=request.headers.get("Authorization","")
        mobile=bool(authorization and request.path.startswith("/api/") and test_auth)
        if mobile:
            g.native_bearer_request=True
            if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{40,128}",authorization):
                return jsonify(error="Invalid mobile token"),401
            digest=hashlib.sha256(authorization[7:].encode()).hexdigest()
            uid=services.tokens.mobile_uid(digest)
            if uid is None:return jsonify(error="Session expired"),401
            # Do not inherit browser credentials, CSRF or elevation from cookies.
            session.clear()
            session["user"]={"id":uid}
            g.mobile_authenticated=True
            g.mobile_token_hash=digest
        user = session.get("user")
        token = session.get("web_session_id")
        raw_id = user.get("id") if isinstance(user, dict) else None
        ident = str(raw_id) if type(raw_id) in (str, int) else ""
        if not ident.isascii() or not ident.isdecimal() or len(ident)>19 or (not mobile and (not isinstance(token,str) or not token or len(token)>128)):
            return jsonify(error="Sign in required"), 401
        uid = int(ident)
        if not 0 < uid < 2**63:
            return jsonify(error="Sign in required"), 401
        if not mobile and not services.security.active_session(uid, token):
            return jsonify(error="Session expired"), 401
        stored = services.roster.get_user(uid)
        if not stored:
            return jsonify(error="Access denied"), 403
        role = stored.get("role")
        if role in ("manager", "admin"):
            role = "super_admin"
        if role not in ("agent", "super_admin", "developer"):
            return jsonify(error="Access denied"), 403
        g.native_actor = {**stored, "id":uid, "role":role}
        # Shared legacy-contract handlers read session.user. Refresh identity
        # from the roster so a signed but outdated role is never authoritative.
        session["user"]={**user,"id":uid,"role":role,"first_name":stored.get("name") or user.get("first_name",""),"username":stored.get("username","")}
        g.native_pages = set(services.permissions.load().get(role, ()))
        required = (
            "parts_manual" if endpoint.startswith("api_parts_") else
            "cases" if endpoint in ("api_case_detail", "api_report", "api_workspace_write") or endpoint.startswith(("api_native_workspace_", "api_native_attachment_", "api_smart_", "fleet_sheets.")) else
            "kurtex_intelligence" if endpoint.startswith("api_knowledge_") else
            "ai_assistant" if endpoint.startswith("api_ai_") or endpoint == "api_video_transcript" else None
        )
        if required and required not in g.native_pages and role != "developer":
            return jsonify(error="Page access denied"), 403
        if writing and not mobile:
            csrf = session.get("workspace_csrf")
            supplied = request.headers.get("X-Workspace-CSRF", "")
            if not isinstance(csrf, str) or not csrf or not supplied or not hmac.compare_digest(csrf.encode(), supplied.encode()):
                return jsonify(error="Reload the page before updating reports."), 403

        if app.config.get("NATIVE_PRODUCTION") is True or app.config.get("NATIVE_TEST_RATE_LIMITS") is True:
            return check_request_limit(services.security,uid,endpoint,request.method)
