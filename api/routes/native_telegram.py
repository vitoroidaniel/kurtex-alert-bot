"""Native Telegram media and avatar routes. Reports are submitted in bot chat."""
import io
import re
from flask import g,jsonify,request,send_file

MAX_MEDIA=20*1024*1024


def register(app,services,*,provider=None):
    def can_read(case):
        return case and "cases" in g.native_pages and (g.native_actor["role"]=="developer" or not (case.get("is_test") or case.get("is_testing")))
    @app.get("/api/cases/<case_id>/media/<int:index>")
    def api_native_telegram_media(case_id,index):
        case=services.cases.get(case_id)
        if not can_read(case):return jsonify(error="Attachment unavailable."),404
        media=case.get("media") or []
        if not isinstance(media,list) or index>=len(media):return jsonify(error="Attachment unavailable."),404
        item=media[index]
        kind,fid=(str(item[0]),str(item[1])) if isinstance(item,(tuple,list)) and len(item)>=2 else (str(item.get("type") or item.get("kind") or ""),str(item.get("file_id") or item.get("id") or "")) if isinstance(item,dict) else ("","")
        if kind not in ("photo","video","document") or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}",fid):return jsonify(error="Attachment unavailable."),404
        if provider is None:return jsonify(error="Telegram media provider unavailable."),503
        try:raw,mime,name=provider.download(fid)
        except OverflowError:return jsonify(error="Telegram file exceeds 20 MB.",code="telegram_file_too_large"),413
        except LookupError:return jsonify(error="Telegram file unavailable.",code="telegram_file_unavailable"),404
        except Exception:return jsonify(error="Telegram temporarily unavailable.",code="telegram_upstream"),502
        if not isinstance(raw,bytes) or len(raw)>MAX_MEDIA:return jsonify(error="Telegram file exceeds 20 MB."),413
        inline=mime in ("image/jpeg","image/png","image/gif","image/webp","video/mp4","video/webm","application/pdf")
        return send_file(io.BytesIO(raw),mimetype=mime if inline else "application/octet-stream",as_attachment=not inline,download_name=name,conditional=True)
    @app.delete("/api/workspace/cases/<case_id>/telegram-media/<int:index>")
    def api_native_telegram_remove(case_id,index):
        if "cases" not in g.native_pages:return jsonify(error="Access denied."),403
        data=request.get_json(silent=True) or {}
        if not isinstance(data,dict) or not isinstance(data.get("revision"),str):return jsonify(error="Reload the case and supply its revision."),400
        try:services.lifecycle.remove_telegram_media(case_id,index,g.native_actor,data["revision"])
        except PermissionError as exc:return jsonify(error=str(exc)),403
        except LookupError as exc:return jsonify(error=str(exc)),404
        except ValueError as exc:return jsonify(error=str(exc)),409
        return jsonify(ok=True,message="Telegram attachment reference removed.")
    @app.get("/api/avatar/<int:tg_user_id>")
    def api_native_telegram_avatar(tg_user_id):
        if not services.roster.get_user(tg_user_id):return ("",404)
        if provider is None:return ("",503)
        try:raw,mime,name=provider.avatar(tg_user_id)
        except LookupError:return ("",404)
        except Exception:return ("",502)
        if mime not in ("image/jpeg","image/png","image/webp") or not isinstance(raw,bytes) or len(raw)>2*1024*1024:return ("",404)
        return send_file(io.BytesIO(raw),mimetype=mime,download_name=name)
