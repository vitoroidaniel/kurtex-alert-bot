"""Account sign-in and logout routes. Existing SSO, cookies and session rules stay in their original helpers."""
import json
import urllib.parse
from flask import redirect, request, session
from backend.storage import web_security


def register(app, DATA_DIR, logger, verify_telegram_login, _web_login_csrf_valid, _finish_web_login, _remembered_web_accounts, _web_remember_grants, _write_remembered_web_accounts, _update_web_remember_grants):
    @app.route("/auth/telegram", methods=["GET", "POST"])
    def telegram_auth():
        if not web_security.attempt(DATA_DIR,"login-telegram:"+str(request.remote_addr),limit=40):
            from backend.storage import security_events
            security_events.record(DATA_DIR,"","login throttled","denied")
            return "Too many sign-in attempts. Retry in five minutes.",429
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
            logger.warning("[AUTH] Rejected Telegram web sign-in user_id=%s", user_id)
            return redirect("/login?account=new&error=unauthorized")
        return _finish_web_login(user_id, stored, data, remember)


    @app.post("/auth/account-code")
    def account_code_login():
        if not web_security.attempt(DATA_DIR,"login-code:"+str(request.remote_addr),limit=20):
            from backend.storage import security_events
            security_events.record(DATA_DIR,"","login throttled","denied")
            return "Too many sign-in attempts. Retry in five minutes.",429
        if not _web_login_csrf_valid():
            return redirect("/login?error=invalid&switch=1")
        from backend.web_account_codes import consume_code
        from backend.storage.user_store import get_user
        selected = request.form.get("account", "")
        if selected and (not selected.isdecimal() or len(selected) > 20 or int(selected) not in _remembered_web_accounts()):
            return redirect("/login?error=invalid&switch=1")
        uid = consume_code(DATA_DIR, request.form.get("code", "").strip(), int(selected) if selected else None)
        stored = get_user(uid) if uid else None
        if not stored:
            from backend.storage import security_events
            security_events.record(DATA_DIR,"","login rejected","denied")
            return redirect("/login?" + urllib.parse.urlencode({"error": "code", "account": selected or "new", "method": "code"}))
        return _finish_web_login(uid, stored, {}, request.form.get("remember") == "1")


    @app.post("/auth/remembered")
    def remembered_account_login():
        if not web_security.attempt(DATA_DIR,"login-remember:"+str(request.remote_addr),limit=40):
            from backend.storage import security_events
            security_events.record(DATA_DIR,"","login throttled","denied")
            return "Too many sign-in attempts. Retry in five minutes.",429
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
        if not stored or not web_remember_grants.consume(DATA_DIR, uid, token):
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
        user=session.get("user") or {}
        token=session.get("web_session_id")
        if user.get("id") and token:
            web_security.revoke(DATA_DIR,user["id"],web_security.digest(token))
        session.clear()
        return redirect("/login")


    # в”Ђв”Ђ Persistent UI preferences в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ


    return telegram_auth, account_code_login, remembered_account_login, forget_accounts, forget_account, logout
