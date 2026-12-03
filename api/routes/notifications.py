"""Notification routes call a domain service, not SQL."""
from flask import jsonify, session


def register_notification_routes(app, *, service, user_key, is_trainer, csrf_error):
    def _read_notifications():
        return service.read_recent()

    def _write_notifications(items):
        service.replace_all(items)

    def _notify_user(kind, title, message, severity="info"):
        service.notify(user_key(), kind, title, message, severity)

    @app.route("/api/notifications")
    def api_notifications():
        if not session.get("user"):
            return jsonify({"error":"unauthorized"}),401
        return jsonify(service.inbox(user_key(), is_trainer()))

    @app.route("/api/notifications", methods=["DELETE"])
    def api_notifications_delete_all():
        if not (session.get("user") or {}).get("id"):
            return jsonify({"error": "Sign in required."}), 401
        csrf = csrf_error()
        if csrf:
            return csrf
        return jsonify({"ok": True, "deleted": service.delete(user_key())})

    @app.route("/api/notifications/<nid>", methods=["DELETE"])
    def api_notification_delete(nid):
        if not (session.get("user") or {}).get("id"):
            return jsonify({"error": "Sign in required."}), 401
        csrf = csrf_error()
        if csrf:
            return csrf
        return jsonify({"ok": True, "deleted": service.delete(user_key(), nid)})

    @app.route("/api/notifications/<nid>/seen", methods=["POST"])
    def api_notification_seen(nid):
        if not session.get("user"):
            return jsonify({"error":"unauthorized"}),401
        service.mark_seen(user_key(), nid)
        return jsonify({"ok":True})

    @app.route("/api/notifications/seen-all", methods=["POST"])
    def api_notifications_seen_all():
        if not session.get("user"):
            return jsonify({"error":"unauthorized"}),401
        service.mark_seen(user_key())
        return jsonify({"ok":True})

    return (_read_notifications, _write_notifications, _notify_user, api_notifications,
            api_notifications_delete_all, api_notification_delete, api_notification_seen,
            api_notifications_seen_all)
