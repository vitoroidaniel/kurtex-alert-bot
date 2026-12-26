"""Account sign-in and logout routes. Existing SSO, cookies and session rules stay in their original helpers."""
import json
import urllib.parse
from flask import redirect, request, session


def register(app, DATA_DIR, logger, verify_telegram_login, _web_login_csrf_valid, _finish_web_login, _remembered_web_accounts, _web_remember_grants, _write_remembered_web_accounts, _update_web_remember_grants, *, security=None, tokens=None, user_lookup=None, audit=None):
    dependencies=(security,tokens,user_lookup,audit)
    if any(x is not None for x in dependencies) and any(x is None for x in dependencies):
        raise ValueError("All native authentication dependencies must be supplied together")
    if security is None:
        from backend.storage import web_security
        from backend.storage import security_events
        from backend import web_account_codes, web_remember_grants
        attempt=lambda key,limit:web_security.attempt(DATA_DIR,key,limit=limit)
        revoke=lambda uid,token:web_security.revoke(DATA_DIR,uid,web_security.digest(token))
        consume_code=lambda code,uid:web_account_codes.consume_code(DATA_DIR,code,uid)
        consume_grant=lambda uid,token:web_remember_grants.consume(DATA_DIR,uid,token)
        def user_lookup(uid):
            from backend.storage.user_store import get_user
            return get_user(uid)
        audit=lambda actor,action,outcome:security_events.record(DATA_DIR,actor,action,outcome)
    else:
        from backend.storage.web_security import digest
        attempt=security.attempt
        revoke=lambda uid,token:security.revoke(uid,digest(token))
        consume_code=tokens.consume_code
        consume_grant=tokens.consume_grant

    @app.route("/auth/telegram", methods=["GET", "POST"])
    def telegram_auth():
        if security is not None and request.method != "POST":return "Use the Telegram sign-in form.",405
        if not attempt("login-telegram:"+str(request.remote_addr),limit=40):
            audit("","login throttled","denied")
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
        stored = user_lookup(user_id)
        if not stored:
            logger.warning("[AUTH] Rejected Telegram web sign-in user_id=%s", user_id)
            return redirect("/login?account=new&error=unauthorized")
        # Native widget assertions are one-use across all API workers.
        if security is not None and not security.attempt("telegram-assertion:"+data["hash"],limit=1,seconds=86400):
            audit(user_id,"telegram assertion replay","denied")
            return redirect("/login?account=new&error=invalid")
        return _finish_web_login(user_id, stored, data, remember)


    @app.post("/auth/account-code")
    def account_code_login():
        if not attempt("login-code:"+str(request.remote_addr),limit=20):
            audit("","login throttled","denied")
            return "Too many sign-in attempts. Retry in five minutes.",429
        if not _web_login_csrf_valid():
            return redirect("/login?error=invalid&switch=1")
        selected = request.form.get("account", "")
        if selected and (not selected.isdecimal() or len(selected) > 20 or int(selected) not in _remembered_web_accounts()):
            return redirect("/login?error=invalid&switch=1")
        uid = consume_code(request.form.get("code", "").strip(), int(selected) if selected else None)
        stored = user_lookup(uid) if uid else None
        if not stored:
            audit("","login rejected","denied")
            return redirect("/login?" + urllib.parse.urlencode({"error": "code", "account": selected or "new", "method": "code"}))
        return _finish_web_login(uid, stored, {}, request.form.get("remember") == "1")


    @app.post("/auth/remembered")
    def remembered_account_login():
        if not attempt("login-remember:"+str(request.remote_addr),limit=40):
            audit("","login throttled","denied")
            return "Too many sign-in attempts. Retry in five minutes.",429
        if not _web_login_csrf_valid():
            return redirect("/login?error=invalid&switch=1")
        selected = request.form.get("account", "")
        if not selected.isdecimal() or len(selected) > 20 or int(selected) not in _remembered_web_accounts():
            return redirect("/login?error=invalid&switch=1")
        uid = int(selected)
        stored = user_lookup(uid)
        token = _web_remember_grants().get(selected)
        if not stored or not consume_grant(uid, token):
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
            revoke(user["id"],token)
        session.clear()
        return redirect("/login")


    # в”Ђв”Ђ Persistent UI preferences в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ


    return telegram_auth, account_code_login, remembered_account_login, forget_accounts, forget_account, logout
