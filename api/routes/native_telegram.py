"""Native Telegram Mini App and bounded media routes. No implicit external calls."""
import hashlib
import hmac
import io
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl
from flask import g,jsonify,request,send_file,render_template
from jinja2 import Environment,FileSystemLoader,select_autoescape

FIELDS=("vehicle_type","unit_number","driver","issue","load","pickup","delivery","location","setpoint","current_temp","temp_recorder","comments","priority")
MAX_MEDIA=20*1024*1024

def verify_init(raw,token,now=None):
    if not token or not isinstance(raw,str) or not 1<=len(raw)<=16384:return None
    try:
        pairs=parse_qsl(raw,keep_blank_values=True,strict_parsing=True,max_num_fields=32)
        data=dict(pairs)
        if len(data)!=len(pairs):return None
        supplied=data.pop("hash","")
        stamp=int(data.get("auth_date","0"))
        age=(time.time() if now is None else now)-stamp
        if not -60<=age<=900 or not re.fullmatch(r"[a-f0-9]{64}",supplied):return None
        secret=hmac.new(b"WebAppData",token.encode(),hashlib.sha256).digest()
        expected=hmac.new(secret,"\n".join(f"{k}={v}" for k,v in sorted(data.items())).encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied,expected):return None
        user=json.loads(data.get("user","{}"))
        uid=user.get("id")
        return uid if type(uid) is int and 0<uid<2**63 else None
    except (ValueError,TypeError,AttributeError):return None

def register(app,services,*,bot_token=None,provider=None,queue=None):
    def actor():
        uid=verify_init(request.headers.get("X-Telegram-Init-Data",""),bot_token)
        user=services.roster.get_user(uid) if uid else None
        if not user:return None
        role=user.get("role")
        if role in ("manager","admin"):role="super_admin"
        if role not in ("agent","super_admin","developer") or "cases" not in services.permissions.load().get(role,[]):return None
        return {**user,"id":uid,"role":role}
    def linked(user,cid):
        if not isinstance(cid,str) or not 1<=len(cid)<=160:return None
        case=services.cases.get(cid)
        if not case or case.get("status") not in ("assigned","reported") or case.get("closed_at") or case.get("board_hidden"):return None
        if str(case.get("agent_id"))!=str(user["id"]) or ((case.get("is_test") or case.get("is_testing")) and user["role"]!="developer"):return None
        return case
    @app.get("/telegram/report")
    def native_telegram_form():
        if not bot_token:return jsonify(error="Telegram Mini App not enabled."),503
        env=Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[2]/"templates"),autoescape=select_autoescape())
        return env.get_template("telegram_report.html").render(native_queued=True)
    @app.get("/api/telegram-report/case")
    def native_telegram_case():
        user=actor()
        if not user:return jsonify(error="Open this report from Kurtex in Telegram."),401
        case=linked(user,request.args.get("case_id",""))
        if not case:return jsonify(error="Case unavailable."),404
        return jsonify({k:case.get(k,"") for k in ("id","driver_name","group_name","description")})
    @app.post("/api/telegram-report/submit")
    def native_telegram_submit():
        user=actor()
        if not user:return jsonify(error="Telegram authorization expired."),401
        if queue is None:return jsonify(error="Telegram delivery queue unavailable."),503
        cid=request.form.get("case_id","")
        if not linked(user,cid):return jsonify(error="Case unavailable."),404
        if any(f.filename for f in request.files.getlist("attachments")):
            return jsonify(error="Native Mini App attachments are not enabled; no changes were saved."),503
        data={k:request.form.get(k,"").strip() for k in FIELDS}
        if data["vehicle_type"] not in ("truck","trailer","reefer") or not data["unit_number"] or not data["issue"] or any(len(v)>1200 for v in data.values()):
            return jsonify(error="Equipment, unit number and issue are required; fields must be within limits."),400
        if data["priority"] not in ("low","medium","high"):data["priority"]="medium"
        data["handler"]=user.get("name") or "Kurtex user"
        text="Case Report — "+data["vehicle_type"].title()+"\n"+"\n".join(k.replace("_"," ").title()+": "+v for k,v in data.items() if v)
        if len(text.encode("utf-16-le"))//2>4000:return jsonify(error="Report too long for Telegram."),400
        try:result=services.lifecycle.queue_miniapp_report(cid,user,data,text,queue)
        except PermissionError:return jsonify(error="Access denied."),403
        except LookupError:return jsonify(error="Case is no longer active."),409
        except ValueError as exc:return jsonify(error=str(exc)),400
        return jsonify(ok=True,delivery="queued",**result),202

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
