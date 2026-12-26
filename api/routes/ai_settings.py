"""What developers control about Kurtex AI, with an injected document store."""
from flask import jsonify, request, session

from backend.ai import ai_settings


def register(app, is_developer, csrf_error, document):
    @app.route("/api/ai/settings", methods=["GET", "PUT"])
    def api_ai_settings():
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if not is_developer():return jsonify(error="forbidden"),403
        if request.method=="PUT":
            denied=csrf_error()
            if denied:return denied
            data=request.get_json(silent=True) or {}
            try:fresh=ai_settings.clean(data.get("settings"))
            except ValueError as error:return jsonify(error=str(error)),400
            user=session.get("user") or {}
            with document().edit() as saved:
                if str(saved.get("updated_at") or "")!=str(data.get("updated_at") or ""):
                    return jsonify(error="Someone else changed these settings. Reload to see them, then make your change again."),409
                saved.clear();saved.update(fresh,updated_at=ai_settings.now(),updated_by=str(user.get("name") or user.get("first_name") or "Developer")[:120])
        saved=document().read()
        return jsonify(settings=ai_settings.load(saved),updated_at=saved.get("updated_at") or "",updated_by=saved.get("updated_by") or "",defaults=ai_settings.defaults())
    return api_ai_settings
