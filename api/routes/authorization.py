"""authorization: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
from backend.storage import db as kurtex_db
from flask import jsonify
from flask import request
from flask import session


def register_authorization(*,
    app,
    logger,
    data_dir,
):
    ROLE_PERMISSION_DEFAULTS = {
        "agent": ["overview","cases","missed","kurtex_intelligence","fleet","fleet_intel","parts_manual","ai_assistant","report_issue","my_profile"],
        "super_admin": ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","agents","shifts","users","bot_issues","report_issue","my_profile"],
        "developer": ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","ai_knowledge","agents","shifts","bot_issues","report_issue","users","developer","my_profile"],
    }
    ROLE_PERMISSION_PAGES = ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","ai_knowledge","agents","shifts","users","bot_issues","report_issue"]

    def _load_role_permissions():
        data = {k: list(v) for k, v in ROLE_PERMISSION_DEFAULTS.items()}
        try:
            with kurtex_db.read_conn(data_dir()) as conn:
                rows = conn.execute("SELECT role, pages_json FROM role_permissions").fetchall()
                seeded = conn.execute("SELECT value FROM meta WHERE key='shifts_perm_seeded'").fetchone()
                fb_seeded = conn.execute("SELECT value FROM meta WHERE key='bot_issues_perm_seeded'").fetchone()
                users_seeded = conn.execute("SELECT value FROM meta WHERE key='users_perm_seeded'").fetchone()
                for r in rows:
                    role = r["role"]
                    if role in ("agent", "super_admin"):
                        vals = json.loads(r["pages_json"])
                        if isinstance(vals, list):
                            data[role] = [x for x in vals if x in ROLE_PERMISSION_PAGES or x == "my_profile"]
                if rows and not seeded and "shifts" not in data["super_admin"]:
                    data["super_admin"].append("shifts")
                if rows and not fb_seeded and "bot_issues" not in data["super_admin"]:
                    data["super_admin"].append("bot_issues")
                if rows and not users_seeded and "users" not in data["super_admin"]:
                    data["super_admin"].append("users")
            if rows and (not seeded or not fb_seeded or not users_seeded):
                with kurtex_db.write_tx(data_dir()) as wconn:
                    wconn.execute(
                        "INSERT INTO role_permissions(role, pages_json) VALUES('super_admin', ?) "
                        "ON CONFLICT(role) DO UPDATE SET pages_json=excluded.pages_json",
                        (json.dumps(data["super_admin"]),),
                    )
                    for mkey in ("shifts_perm_seeded", "bot_issues_perm_seeded", "users_perm_seeded"):
                        wconn.execute(
                            "INSERT INTO meta(key, value) VALUES(?, '1') "
                            "ON CONFLICT(key) DO UPDATE SET value='1'",
                            (mkey,),
                        )
        except Exception as e:
            logger.warning("Role permissions read failed: %s", e)
        data["developer"] = list(ROLE_PERMISSION_DEFAULTS["developer"])
        for role in data:
            if "overview" not in data[role]: data[role].insert(0, "overview")
            if "my_profile" not in data[role]: data[role].append("my_profile")
            if "report_issue" not in data[role]: data[role].append("report_issue")
        return data

    def _save_role_permissions(data, *, editable_roles=("agent", "super_admin")):
        existing = _load_role_permissions()
        clean = {}
        with kurtex_db.write_tx(data_dir()) as conn:
            for role in ("agent", "super_admin"):
                vals = data.get(role, existing[role]) if role in editable_roles else existing[role]
                clean[role] = [x for x in ROLE_PERMISSION_PAGES if x in vals]
                if "overview" not in clean[role]: clean[role].insert(0, "overview")
                conn.execute(
                    "INSERT INTO role_permissions(role, pages_json) VALUES(?, ?) "
                    "ON CONFLICT(role) DO UPDATE SET pages_json=excluded.pages_json",
                    (role, json.dumps(clean[role])),
                )
            for mkey in ("shifts_perm_seeded", "bot_issues_perm_seeded", "users_perm_seeded"):
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, '1') "
                    "ON CONFLICT(key) DO UPDATE SET value='1'",
                    (mkey,),
                )
        return clean

    def _website_role(role):
        return "super_admin" if role in ("manager","admin","super_admin") else ("developer" if role=="developer" else "agent")

    def _current_allowed_pages():
        user=session.get("user") or {}; return _load_role_permissions().get(_current_viewer_role(user), ROLE_PERMISSION_DEFAULTS["agent"])

    def _users_manager_only():
        if _developer_only():
            return True
        user = session.get("user") or {}
        eff_role = _current_viewer_role(user)
        raw_role = str(user.get("role") or "agent").lower()
        return eff_role == "super_admin" or raw_role in ("manager", "admin", "super_admin")

    @app.route("/api/developer/permissions", methods=["GET","PUT"])
    def api_developer_permissions():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        if not _users_manager_only(): return jsonify({"error":"forbidden"}),403
        is_dev = _developer_only()
        if request.method=="GET": return jsonify({"permissions":_load_role_permissions(),"pages":ROLE_PERMISSION_PAGES,"can_edit_manager":is_dev})
        payload=request.get_json(silent=True) or {}; incoming=payload.get("permissions") or {}
        if not isinstance(incoming,dict): return jsonify({"error":"Invalid permissions."}),400
        editable = ("agent", "super_admin") if is_dev else ("agent",)
        saved=_save_role_permissions(incoming, editable_roles=editable)
        return jsonify({"ok":True,"permissions":_load_role_permissions(),"can_edit_manager":is_dev})

    # в”Ђв”Ђ Developer workspace в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ
    def _developer_only():
        user = session.get("user") or {}
        return user.get("role") == "developer" or _current_viewer_role(user) == "developer"


    def _current_viewer_role(session_user):
        from backend.storage.user_store import get_user
        uid = (session_user or {}).get("id")
        stored = get_user(uid) if uid is not None else None
        return _website_role((stored or session_user or {}).get("role"))

    return (
        ROLE_PERMISSION_DEFAULTS,
        ROLE_PERMISSION_PAGES,
        _load_role_permissions,
        _save_role_permissions,
        _website_role,
        _current_allowed_pages,
        _users_manager_only,
        api_developer_permissions,
        _developer_only,
        _current_viewer_role,
    )
