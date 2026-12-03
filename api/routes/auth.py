"""auth: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.parse, urllib.request
from flask import jsonify
from flask import render_template
from flask import request
from flask import session
from flask import redirect
from itsdangerous import URLSafeTimedSerializer
from itsdangerous import BadSignature


def register_auth(*,
    app,
    data_dir,
    web_login_complete,
    BOT_TOKEN,
):
    def verify_telegram_login(data):
        if not BOT_TOKEN:
            return False
        check_hash = data.get("hash", "")
        try:
            age = time.time() - int(data.get("auth_date", 0))
            if int(data.get("id", 0)) <= 0 or not 0 <= age <= 86400:
                return False
        except (ValueError, TypeError, OverflowError):
            return False
        if not isinstance(check_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", check_hash):
            return False
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()) if k != "hash")
        secret = hashlib.sha256(BOT_TOKEN.encode()).digest()
        computed = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(computed, check_hash)


    def get_bot_username():
        return os.getenv("BOT_USERNAME", "")



    def _remembered_web_accounts():
        signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-account-picker-v1")
        try:
            ids = signer.loads(request.cookies.get("kurtex_accounts", ""), max_age=2592000)
            return [int(uid) for uid in ids[:5]] if isinstance(ids, list) else []
        except (BadSignature, ValueError, TypeError):
            return []


    def _web_remember_grants():
        signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-web-remember-v1")
        try:
            values = signer.loads(request.cookies.get("kurtex_remember", ""), max_age=2592000)
            if not isinstance(values, dict):
                return {}
            return {key: value for key, value in list(values.items())[:5]
                    if isinstance(key, str) and key.isdecimal() and len(key) <= 20
                    and isinstance(value, str) and len(value) == 43}
        except (BadSignature, ValueError, TypeError):
            return {}


    def _write_web_remember_grants(response, values):
        if values:
            signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-web-remember-v1")
            response.set_cookie("kurtex_remember", signer.dumps(values), max_age=2592000,
                                secure=True, httponly=True, samesite="Lax", path="/")
        else:
            response.delete_cookie("kurtex_remember", path="/", secure=True, httponly=True, samesite="Lax")


    def _update_web_remember_grants(response, ids, current_uid=None, remember=False):
        from backend import web_remember_grants
        values = _web_remember_grants()
        allowed = {str(uid) for uid in ids}
        current = str(current_uid) if current_uid is not None else None
        for key in list(values):
            if key not in allowed or key == current:
                web_remember_grants.revoke(data_dir(), int(key), values.pop(key))
        if remember and current in allowed:
            values[current] = web_remember_grants.issue(data_dir(), current_uid)
        _write_web_remember_grants(response, values)


    def _finish_web_login(user_id, stored, data, remember):
        # Preserve only an in-progress PKCE bridge; regenerate identity and CSRF.
        pending = session.get("web_sso_pending")
        session.clear()
        if pending:
            session["web_sso_pending"] = pending
        session.permanent = remember
        session["user"] = {
            "id": user_id, "first_name": data.get("first_name") or stored.get("name") or "",
            "username": data.get("username") or stored.get("username") or "",
            "photo_url": data.get("photo_url", ""), "role": stored.get("role", "agent"),
        }
        session["workspace_csrf"] = secrets.token_urlsafe(32)
        response = web_login_complete(user_id)
        if response is None:
            response = redirect("/")
        previous_ids = _remembered_web_accounts()
        ids = [uid for uid in previous_ids if uid != user_id]
        if remember:
            ids.insert(0, user_id)
        ids = ids[:5]
        if remember or ids != previous_ids:
            _write_remembered_web_accounts(response, ids)
        _update_web_remember_grants(response, ids, user_id, remember)
        # AJAX sign-in must not follow the cross-origin SSO redirect in fetch.
        # Keep cookies on the same response, then let the browser navigate once.
        if request.method == "POST" and request.headers.get("X-Kurtex-Login") == "partial":
            destination = response.headers.get("Location")
            if destination:
                response.set_data(json.dumps({"next_url": destination}))
                response.status_code = 200
                response.mimetype = "application/json"
                response.headers.pop("Location", None)
        return response

    def _write_remembered_web_accounts(response, ids):
        if ids:
            signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-account-picker-v1")
            response.set_cookie("kurtex_accounts", signer.dumps(ids[:5]), max_age=2592000,
                                secure=True, httponly=True, samesite="Lax", path="/")
        else:
            response.delete_cookie("kurtex_accounts", path="/", secure=True, httponly=True, samesite="Lax")



    def _web_login_csrf_valid():
        token = session.get("web_login_csrf")
        return bool(token and secrets.compare_digest(token, request.form.get("csrf", "")))


    @app.route("/auth/telegram", methods=["GET", "POST"])
    def telegram_auth():
        if request.method == "POST":
            if not _web_login_csrf_valid():
                return redirect("/login?account=new&error=invalid")
            try:
                data = json.loads(request.form.get("payload", "{}"))
            except ValueError:
                return redirect("/login?account=new&error=invalid")
            if not isinstance(data, dict):
                return redirect("/login?account=new&error=invalid")
            remember = request.form.get("remember") == "1"
        else:
            # Older clients did not explicitly opt in to remembered credentials.
            data = dict(request.args)
            remember = False
        if not data.get("hash") or not verify_telegram_login(data):
            return redirect("/login?account=new&error=invalid")
        user_id = int(data.get("id", 0))
        from backend.storage.user_store import get_user
        stored = get_user(user_id)
        if not stored:
            return redirect("/login?account=new&error=unauthorized")
        return _finish_web_login(user_id, stored, data, remember)


    @app.post("/auth/account-code")
    def account_code_login():
        if not _web_login_csrf_valid():
            return redirect("/login?error=invalid&switch=1")
        from backend.web_account_codes import consume_code
        from backend.storage.user_store import get_user
        selected = request.form.get("account", "")
        if selected and (not selected.isdecimal() or len(selected) > 20 or int(selected) not in _remembered_web_accounts()):
            return redirect("/login?error=invalid&switch=1")
        uid = consume_code(data_dir(), request.form.get("code", "").strip(), int(selected) if selected else None)
        stored = get_user(uid) if uid else None
        if not stored:
            return redirect("/login?" + urllib.parse.urlencode({"error": "code", "account": selected or "new", "method": "code"}))
        return _finish_web_login(uid, stored, {}, request.form.get("remember") == "1")


    @app.post("/auth/remembered")
    def remembered_account_login():
        if not _web_login_csrf_valid():
            return redirect("/login?error=invalid&switch=1")
        selected = request.form.get("account", "")
        if not selected.isdecimal() or len(selected) > 20 or int(selected) not in _remembered_web_accounts():
            return redirect("/login?error=invalid&switch=1")
        from backend import web_remember_grants
        from backend.storage.user_store import get_user
        uid = int(selected)
        stored = get_user(uid)
        token = _web_remember_grants().get(selected)
        if not stored or not web_remember_grants.consume(data_dir(), uid, token):
            return redirect("/login?" + urllib.parse.urlencode({"account": selected, "method": "code", "error": "remember_expired"}))
        return _finish_web_login(uid, stored, {}, True)


    @app.post("/auth/forget-accounts")
    def forget_accounts():
        if not _web_login_csrf_valid():
            return redirect("/login?error=invalid&switch=1")
        response = redirect("/login?switch=1")
        _write_remembered_web_accounts(response, [])
        _update_web_remember_grants(response, [])
        return response


    @app.post("/auth/forget-account")
    def forget_account():
        if not _web_login_csrf_valid():
            return redirect("/login?error=invalid&switch=1")
        selected = request.form.get("account", "")
        if not selected.isdecimal() or len(selected) > 20:
            return redirect("/login?error=invalid&switch=1")
        response = redirect("/login?switch=1")
        ids = [uid for uid in _remembered_web_accounts() if uid != int(selected)]
        _write_remembered_web_accounts(response, ids)
        _update_web_remember_grants(response, ids)
        return response


    @app.route("/logout")
    def logout():
        session.clear()
        return redirect("/login?switch=1")


    # в”Ђв”Ђ Persistent UI preferences в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ


    @app.route("/login")
    def login():
        from backend.storage.user_store import get_user
        from backend import web_remember_grants
        grants = _web_remember_grants()
        accounts = []
        for uid in _remembered_web_accounts():
            stored = get_user(uid)
            if stored:
                accounts.append({"id": uid, "name": stored.get("name") or stored.get("username") or "Telegram account", "username": stored.get("username") or "",
                                 "trusted": web_remember_grants.active(data_dir(), uid, grants.get(str(uid)))})
        csrf = session.get("web_login_csrf") or secrets.token_urlsafe(32)
        session["web_login_csrf"] = csrf
        requested = request.args.get("account", "")
        selected = next((account for account in accounts if str(account["id"]) == requested), None)
        if selected:
            view = "verify"
            method = "code"
        elif requested == "new" or not accounts:
            view = "new"
            # The Telegram widget can reuse its own browser account. Once there are
            # saved accounts, all new profiles must use explicit account verification.
            method = "code" if accounts or request.args.get("method") == "code" else "telegram"
        else:
            view = "choose"
            method = ""
        return render_template("telegram_login.html", bot_username=get_bot_username(), error=request.args.get("error"),
                               accounts=accounts, csrf=csrf, view=view, selected=selected, method=method)

    @app.route("/")
    def index():
        # The API service redirects users to the separately deployed frontend.
        target = os.getenv("DESKTOP_PUBLIC_URL", "").strip().rstrip("/")
        if target.startswith("https://"):
            return redirect(target)
        return jsonify({"service": "kurtex-bot-api", "status": "running"})

    return (
        verify_telegram_login,
        get_bot_username,
        _remembered_web_accounts,
        _web_remember_grants,
        _write_web_remember_grants,
        _update_web_remember_grants,
        _finish_web_login,
        _write_remembered_web_accounts,
        _web_login_csrf_valid,
        telegram_auth,
        account_code_login,
        remembered_account_login,
        forget_accounts,
        forget_account,
        logout,
        login,
        index,
    )
