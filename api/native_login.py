"""Native browser login composition for isolated PostgreSQL HTTP rehearsals.

Reuse the existing route and PKCE contracts, with explicit PostgreSQL
dependencies. No legacy server startup or SQLite token/session fallback.
Production composition remains disabled until all release gates are met.
"""
import hashlib
import hmac
import json
import re
import secrets
import time

from flask import redirect, request, session
from itsdangerous import BadSignature, URLSafeTimedSerializer
from api.routes import auth
from backend.web_login_flow import select_login_view
from backend.web_sso import register_web_sso
from backend.mobile_auth import register_mobile_auth

COOKIE_TTL = 30 * 86400
ROLES = {"agent", "super_admin", "developer", "manager", "admin"}


def verify_telegram(data, bot_token):
    if not bot_token or not isinstance(data, dict):
        return False
    try:
        uid = int(data.get("id", 0))
        age = time.time() - int(data.get("auth_date", 0))
        if not 0 < uid < 2**63 or not 0 <= age <= 300:
            return False
    except (ValueError, TypeError, OverflowError):
        return False
    signature = data.get("hash")
    if not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature):
        return False
    allowed={"id","first_name","last_name","username","photo_url","auth_date","hash"}
    if set(data)-allowed or any(type(v) not in (str, int) or len(str(v))>2048 or "\n" in str(v) or "\r" in str(v) for v in data.values()):
        return False
    check = "\n".join(f"{key}={value}" for key,value in sorted(data.items()) if key != "hash")
    expected = hmac.new(hashlib.sha256(bot_token.encode()).digest(), check.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def register_native_login(app, services, *, bot_token, render_login):
    if not (app.testing or app.config.get('NATIVE_PRODUCTION') is True) or not isinstance(app.secret_key, str) or len(app.secret_key) < 32:
        raise RuntimeError("Isolated native authentication rehearsal required")
    def lookup(uid):
        stored = services.roster.get_user(uid)
        return stored if stored and stored.get("role") in ROLES else None

    def pages():
        user = lookup(session["user"]["id"])
        role = user["role"] if user else ""
        return services.permissions.load().get("super_admin" if role in ("manager","admin") else role, ())

    complete = register_web_sso(app, None, pages, tokens=services.tokens,
                                user_lookup=lookup, issue_session=services.security.issue, registered=services.security.registered)
    complete_mobile=register_mobile_auth(app,None,pages,tokens=services.tokens,user_lookup=lookup,authenticate=False)
    def signer(salt):
        return URLSafeTimedSerializer(app.secret_key, salt=salt)

    def read_cookie(name, salt, default):
        try:
            return signer(salt).loads(request.cookies.get(name, ""), max_age=COOKIE_TTL)
        except (BadSignature, ValueError, TypeError):
            return default

    def ids():
        values = read_cookie("kurtex_accounts", "kurtex-account-picker-v1", [])
        if not isinstance(values, list):
            return []
        return list(dict.fromkeys(uid for uid in values[:5] if type(uid) is int and 0 < uid < 2**63))

    def grants():
        values = read_cookie("kurtex_remember", "kurtex-web-remember-v1", {})
        if not isinstance(values, dict):
            return {}
        return {key: value for key,value in list(values.items())[:5]
                if isinstance(key,str) and re.fullmatch(r"[0-9]{1,19}",key) and 0 < int(key) < 2**63
                and isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9_-]{43}",value)}

    def write_cookie(response, name, salt, value):
        if value:
            response.set_cookie(name, signer(salt).dumps(value), max_age=COOKIE_TTL,
                                secure=True, httponly=True, samesite="Lax", path="/")
        else:
            response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="Lax")

    def write_ids(response, values):
        write_cookie(response, "kurtex_accounts", "kurtex-account-picker-v1", values[:5])

    def update_grants(response, values, current_uid=None, remember=False):
        existing = grants()
        allowed = {str(uid) for uid in values}
        current = str(current_uid) if current_uid is not None else None
        for key in list(existing):
            if key not in allowed or key == current:
                services.tokens.revoke_grant(int(key), existing.pop(key))
        if remember and current in allowed:
            existing[current] = services.tokens.issue_grant(current_uid)
        write_cookie(response, "kurtex_remember", "kurtex-web-remember-v1", existing)

    def csrf_valid():
        token = session.get("web_login_csrf")
        value = request.form.get("csrf", "")
        return isinstance(token,str) and bool(token) and hmac.compare_digest(token.encode(), value.encode())

    def finish(uid, stored, data, remember):
        pending = session.get("web_sso_pending")
        mobile_pending=session.get("mobile_oauth")
        previous = session.get("user")
        bearer = session.get("web_session_id")
        prior = session.get("web_previous_browser_session")
        if not previous and isinstance(prior, dict):
            previous, bearer = {"id": prior.get("uid")}, prior.get("token")
        if isinstance(previous,dict) and previous.get("id") and isinstance(bearer,str) and bearer:
            services.security.revoke(int(previous["id"]), hashlib.sha256(bearer.encode()).hexdigest())
        session.clear()
        if pending:
            session["web_sso_pending"] = pending
        session.permanent = remember
        session["user"] = {"id":uid, "first_name":data.get("first_name") or stored.get("name") or "",
                           "username":data.get("username") or stored.get("username") or "",
                           "photo_url":data.get("photo_url",""), "role":stored["role"]}
        session["workspace_csrf"] = secrets.token_urlsafe(32)
        session["web_session_id"] = services.security.issue(uid,"backend")
        if mobile_pending is not None:
            if isinstance(mobile_pending,dict) and 0<=time.time()-float(mobile_pending.get('ts',0))<=600:
                response=complete_mobile(uid,mobile_pending)
                response.headers['Referrer-Policy']='no-referrer'
            else:
                response=redirect("/login?error=mobile")
        else:
            response = complete(uid)
        if response is None:
            response = redirect("/")
        old = ids()
        values = [item for item in old if item != uid]
        if remember:
            values.insert(0,uid)
        values = values[:5]
        if remember or old != values:
            write_ids(response, values)
        update_grants(response, values, uid, remember)
        if request.method == "POST" and request.headers.get("X-Kurtex-Login") == "partial" and response.headers.get("Location"):
            response.set_data(json.dumps({"next_url":response.headers.pop("Location")}))
            response.status_code = 200
            response.mimetype = "application/json"
        return response

    @app.get("/login")
    def native_login():
        saved = grants()
        accounts = []
        for uid in ids():
            stored = lookup(uid)
            if stored:
                accounts.append({"id":uid, "name":stored.get("name") or stored.get("username") or "Telegram account",
                                 "username":stored.get("username") or "",
                                 "trusted":services.tokens.active_grant(uid,saved.get(str(uid)))})
        csrf = session.get("web_login_csrf") or secrets.token_urlsafe(32)
        session["web_login_csrf"] = csrf
        view, method, selected = select_login_view(accounts, request.args.get("account",""),
                                                    request.args.get("method",""), switch=request.args.get("switch") == "1")
        return render_login(accounts=accounts, csrf=csrf, view=view, method=method, selected=selected,
                            error=request.args.get("error"))

    auth.register(app, None, app.logger, lambda data:verify_telegram(data,bot_token), csrf_valid,
                  finish, ids, grants, write_ids, update_grants, security=services.security,
                  tokens=services.tokens, user_lookup=lookup, audit=services.audit.record)
