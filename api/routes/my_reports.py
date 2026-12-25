"""Bugs & Updates for the person who sent a report. The team's side stays in api/server.py."""
from flask import jsonify, request, session


def register(app, csrf_error, user_chats, website_role, logger):
    from backend.storage import feedback_store, my_reports
    from backend.storage.user_store import get_all_user_dicts, get_user

    def person(write=False):
        actor = session.get("user") or {}
        if not actor.get("id"):
            return None, (jsonify({"error": "Sign in required."}), 401)
        stored = get_user(int(actor["id"]))
        if not stored:
            return None, (jsonify({"error": "Not authorized."}), 403)
        if write:
            denied = csrf_error()
            if denied:
                return None, denied
        name = str(stored.get("name") or stored.get("first_name") or stored.get("username") or f"User {actor['id']}")
        return {"id": int(actor["id"]), "name": name}, None

    def source(item, chats):
        """Where the report was sent from: a chat that still exists, or a page."""
        found = item.pop("diagnostics") or {}
        page = str(found.get("page") or "")
        if page.startswith("ai:"):
            wanted, chat_id = page[3:], str(found.get("chat") or "")
            chat = next((c for c in chats() if str(c.get("id")) == chat_id or (not chat_id and wanted != "latest" and any(str(m.get("id")) == wanted for m in c.get("messages") or []))), None)
            return {"kind": "chat", "id": str(chat["id"]), "title": str(chat.get("title") or "")[:120]} if chat else {"kind": "chat", "id": ""}
        return {"kind": "page", "page": page[:60]} if page else None

    def team(but):
        return [u["id"] for u in get_all_user_dicts() if u.get("role") in ("developer", "super_admin") and int(u.get("id") or 0) != but]

    def tell(users, **words):
        try:
            feedback_store.notify_feedback_users(users, **words)
        except Exception:
            logger.exception("Unable to publish report notification")

    @app.route("/api/bot/feedback/mine", methods=["GET"])
    def api_bot_feedback_mine():
        actor, error = person()
        if error:
            return error
        try:
            limit = int(request.args.get("limit") or 30)
        except ValueError:
            limit = 30
        data, kept = my_reports.list_mine(actor["id"], limit), []

        def chats():
            if not kept:
                kept.append(user_chats())
            return kept[0]
        names = {str(u["id"]): str(u.get("name") or u.get("first_name") or u.get("username") or "") for u in get_all_user_dicts()}
        for item in data["items"]:
            item["source"] = source(item, chats)
            item["assignee"] = names.get(str(item.pop("assigned_to")), "")
        return jsonify(data)

    @app.route("/api/bot/feedback/unread", methods=["GET"])
    def api_bot_feedback_unread():
        actor, error = person()
        return error or jsonify({"unread": my_reports.count_unread(actor["id"])})

    @app.route("/api/bot/feedback/known", methods=["GET"])
    def api_bot_feedback_known():
        actor, error = person()
        return error or jsonify({"items": my_reports.list_known(actor["id"])})

    @app.route("/api/bot/feedback/<feedback_id>/own/<action>", methods=["POST"])
    def api_bot_feedback_own(feedback_id, action):
        """seen, reopen, edit, withdraw, hide: only on a report the person sent. me-too: on a known problem."""
        actor, error = person(write=True)
        if error:
            return error
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        try:
            if action == "seen":
                if not my_reports.mark_seen(feedback_id, actor["id"]):
                    raise LookupError("Report not found.")
            elif action == "reopen":
                my_reports.reopen(feedback_id, actor["id"], actor["name"], body.get("message") or "")
                tell(team(actor["id"]), title="Report opened again", message=f"{actor['name']} says the problem is still there.", feedback_id=feedback_id, kind="issue_reply")
            elif action == "edit":
                my_reports.edit(feedback_id, actor["id"], actor["name"], body.get("message"), str(body.get("category") or ""))
            elif action == "withdraw":
                my_reports.withdraw(feedback_id, actor["id"], actor["name"])
            elif action == "hide":
                my_reports.hide(feedback_id, actor["id"])
            elif action == "me-too":
                my_reports.follow(feedback_id, actor["id"], body.get("on") is not False)
            else:
                return jsonify({"error": "Not found."}), 404
        except LookupError as exc:
            return jsonify({"error": str(exc).strip("'")}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"ok": True})
    return api_bot_feedback_mine
