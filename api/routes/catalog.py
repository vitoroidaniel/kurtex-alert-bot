"""Smart Lists and Parts Manual HTTP endpoints.

Dependencies are supplied by the API composition root. This module has no
dependency on api.server and opens no database connection at import time.
"""
import hmac
from flask import g, jsonify, request, session

def register_catalog_routes(app, *, website_role, load_role_permissions, logger):
    _website_role = website_role
    _load_role_permissions = load_role_permissions

    def _smart_lists_actor(*, write: bool = False, manager: bool = False):
        from backend.storage.user_store import get_user
        actor = session.get("user") or {}
        if not actor.get("id"):
            return None, (jsonify({"error": "Sign in required"}), 401)
        if write:
            token = session.get("workspace_csrf", "")
            if not getattr(g, "mobile_authenticated", False) and (
                not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", ""))
            ):
                return None, (jsonify({"error": "Invalid CSRF token"}), 403)
        stored = get_user(actor["id"])
        if not stored:
            return None, (jsonify({"error": "Session not authorized"}), 403)
        role = _website_role(stored.get("role"))
        perms = _load_role_permissions().get(role, [])
        if "cases" not in perms and role not in ("developer", "super_admin"):
            return None, (jsonify({"error": "Cases access required"}), 403)
        is_manager = role in ("developer", "super_admin", "manager", "admin", "administrator", "owner")
        if manager and not is_manager:
            return None, (jsonify({"error": "Manager access required"}), 403)
        return {"id": str(actor["id"]), "manager": is_manager}, None


    @app.route("/api/smart-lists", methods=["GET", "POST"])
    def api_smart_lists():
        from backend.storage import smart_lists_store
        user, error = _smart_lists_actor(write=request.method != "GET", manager=request.method != "GET")
        if error:
            return error
        if request.method == "GET":
            return jsonify(lists=smart_lists_store.list_all(), can_manage=user["manager"])
        body = request.get_json(silent=True) or {}
        try:
            ident = smart_lists_store.create_list(
                str(body.get("name", "")).strip(),
                body.get("fields"),
                user["id"],
            )
            return jsonify(id=ident), 201
        except ValueError as exc:
            return jsonify(error=str(exc)), 400


    @app.route("/api/smart-lists/<list_id>", methods=["GET", "DELETE", "PUT", "PATCH"])
    def api_smart_list(list_id):
        from backend.storage import smart_lists_store
        user, error = _smart_lists_actor(write=request.method != "GET", manager=request.method != "GET")
        if error:
            return error
        if request.method == "DELETE":
            res = smart_lists_store.archive_list(list_id, user["id"])
            if res == "builtin":
                return jsonify(error="Built-in lists cannot be deleted"), 403
            if res == "not_found":
                return jsonify(error="List not found"), 404
            return jsonify(ok=True)
        if request.method in ("PUT", "PATCH"):
            try:
                item = smart_lists_store.update_list(list_id, request.get_json(silent=True) or {}, user["id"])
            except ValueError as exc:
                return jsonify(error=str(exc)), 400
            return (jsonify(ok=True,list=item) if item else (jsonify(error="List not found"),404))
        item, entries = smart_lists_store.get_list_with_entries(list_id)
        if not item:
            return jsonify(error="List not found"), 404
        return jsonify(list=item, entries=entries, count=item["count"], total=item["count"], can_manage=user["manager"])


    @app.route("/api/smart-lists/<list_id>/entries", methods=["POST"])
    @app.route("/api/smart-lists/<list_id>/entries/<entry_id>", methods=["PUT", "DELETE"])
    def api_smart_list_entries(list_id, entry_id=None):
        from backend.storage import smart_lists_store
        user, error = _smart_lists_actor(write=True)
        if error:
            return error
        if request.method == "DELETE":
            res = smart_lists_store.delete_entry(list_id, entry_id, user["id"])
            if res == "list_not_found":
                return jsonify(error="List not found"), 404
            if res == "entry_not_found":
                return jsonify(error="Entry not found"), 404
            return jsonify(ok=True, id=entry_id)
        body = request.get_json(silent=True) or {}
        try:
            res, saved_id = smart_lists_store.upsert_entry(list_id, body.get("values"), user["id"], entry_id=entry_id)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if res == "list_not_found":
            return jsonify(error="List not found"), 404
        if res == "entry_not_found":
            return jsonify(error="Entry not found"), 404
        return jsonify(ok=True, id=saved_id)


    @app.route("/api/smart-lists/history", methods=["GET"])
    def api_smart_lists_history():
        from backend.storage import smart_lists_store, user_store
        user,error = _smart_lists_actor(manager=True)
        if error: return error
        limit = max(1,min(100,request.args.get("limit",50,type=int) or 50))
        before = max(0,request.args.get("before",0,type=int) or 0)
        rows = smart_lists_store.audit_history(limit,before)
        names = {}
        for row in rows[:limit]:
            actor = row["actor"]
            if actor not in names:
                stored = user_store.get_user(int(actor)) if str(actor).isdigit() else None
                names[actor] = (stored or {}).get("name") or actor
            row["actor_name"] = names[actor]
        return jsonify(events=rows[:limit],next_before=rows[limit-1]["id"] if len(rows)>limit else None)

    @app.route("/api/smart-lists/<list_id>/entries/bulk", methods=["POST"])
    def api_smart_lists_bulk(list_id):
        from backend.storage import smart_lists_store
        user,error = _smart_lists_actor(write=True)
        if error: return error
        try:
            ids = smart_lists_store.bulk_entries(list_id,(request.get_json(silent=True) or {}).get("entries"),user["id"])
        except ValueError as exc:
            return jsonify(error=str(exc)),400
        return (jsonify(ok=True,count=len(ids),ids=ids),201) if ids is not None else (jsonify(error="List not found"),404)

    @app.route("/api/parts/catalog", methods=["GET","POST"])
    def api_parts_catalog():
        from backend.storage import postgres_parts_catalog as catalog
        from backend.storage.user_store import get_user
        actor = session.get("user") or {}
        if not actor.get("id"):
            return jsonify(error="Sign in required"),401
        stored = get_user(actor["id"])
        if not stored:
            return jsonify(error="Session not authorized"),403
        role = _website_role(stored.get("role"))
        manager = role in ("developer","super_admin")
        if not manager and "parts_manual" not in _load_role_permissions().get(role,[]):
            return jsonify(error="Parts Manual access required"),403
        try:
            if request.method == "GET":
                return jsonify(**catalog.page(after=request.args.get("after",""),limit=request.args.get("limit",100,type=int)),can_manage=manager)
            if not manager:
                return jsonify(error="Manager access required"),403
            token = session.get("workspace_csrf","")
            if not token or not hmac.compare_digest(token,request.headers.get("X-Workspace-CSRF","")):
                return jsonify(error="Invalid CSRF token"),403
            return jsonify(item=catalog.save(request.get_json(silent=True),actor["id"]))
        except ValueError as exc:
            return jsonify(error=str(exc)),400
        except Exception:
            logger.warning("Parts catalog request failed")
            return jsonify(error="Parts catalog temporarily unavailable"),503

    return (_smart_lists_actor, api_smart_lists, api_smart_list,
            api_smart_list_entries, api_smart_lists_history, api_smart_lists_bulk,
            api_parts_catalog)
