"""ai chats: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import base64
import re
import uuid
from pathlib import Path
from backend.ai.research import search_research
from backend.ai.media import transcribe_audio_with_metadata
from backend.core.app_time import chicago_now
from flask import jsonify
from flask import request
from flask import session
from flask import Response
from flask import send_file


def register_ai_chats(*,
    app,
    logger,
    data_dir,
    chat_storage,
    ai_serialized,
    _strip_live_board_context,
    _ai_is_trainer,
    _read_ai_knowledge,
    _extract_ai_chat_file,
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN,
    KURTEX_AI_MODEL,
):

    def _ai_user_key():
        user=session.get("user") or {}
        if isinstance(user,dict):
            return str(user.get("id") or user.get("username") or user.get("email") or user.get("first_name") or "user")
        return str(user or "user")

    def _user_chats():
        return chat_storage().read(_ai_user_key())

    def _save_user_chats(chats):
        chat_storage().save(_ai_user_key(),chats)

    def _chat_title(text):
        clean=re.sub(r"\s+"," ",str(text or "")).strip()
        if not clean:
            return "New maintenance chat"
        # Keep mobile/desktop conversation labels concise and scannable.
        words=clean.split()[:5]
        title=" ".join(words).strip(" -:,.!?;")
        return title or "New maintenance chat"

    def _now_iso():
        return chicago_now().isoformat(timespec="seconds")

    @app.route("/api/ai/chats",methods=["GET","POST"])
    @ai_serialized
    def api_ai_chats():
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        chats=_user_chats()
        if request.method=="GET":
            def _chat_summary(c):
                msgs=c.get("messages") or []
                raw_title=str(c.get("title") or "").strip()
                if (not raw_title or raw_title=="New maintenance chat") and msgs:
                    first_user=next((_strip_live_board_context(m.get("content") or m.get("text") or "") for m in msgs if m.get("role")=="user" and (m.get("content") or m.get("text"))), "")
                    raw_title=_chat_title(first_user) if first_user else "Maintenance chat"
                last_entry=next((m for m in reversed(msgs) if (m.get("content") or m.get("text"))), None)
                last_msg=(_strip_live_board_context(last_entry.get("content") or last_entry.get("text") or "") if last_entry and last_entry.get("role")=="user" else str((last_entry or {}).get("content") or (last_entry or {}).get("text") or "").strip())
                preview=re.sub(r"[#*_`>\[\]]+"," ",last_msg)
                preview=re.sub(r"\s+"," ",preview).strip()[:90]
                return {"id":c.get("id"),"title":raw_title or "Maintenance chat","preview":preview,"created_at":c.get("created_at"),
                        "updated_at":c.get("updated_at"),"message_count":len(msgs)}
            summaries=[_chat_summary(c) for c in chats]
            summaries.sort(key=lambda x:x.get("updated_at") or "",reverse=True)
            return jsonify({"items":summaries})
        data=request.get_json(silent=True) or {}; title=str(data.get("title") or "New maintenance chat")[:80]
        cid=uuid.uuid4().hex
        chat={"id":cid,"title":title,"created_at":_now_iso(),"updated_at":_now_iso(),"messages":[]}
        chats.append(chat)
        try:
            _save_user_chats(chats)
        except Exception as e:
            logger.exception("AI chat create/save failed")
            return jsonify({"error":"Unable to create chat. Chat storage is not writable.","detail":str(e)[:240]}),500
        return jsonify(chat),201

    @app.route("/api/ai/chats/<chat_id>",methods=["GET","DELETE","PATCH"])
    @ai_serialized
    def api_ai_chat_item(chat_id):
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        chats=_user_chats(); chat=next((c for c in chats if str(c.get("id"))==chat_id),None)
        if not chat:return jsonify({"error":"Chat not found"}),404
        if request.method=="GET":
            safe=dict(chat)
            safe["messages"]=[({**m,"content":_strip_live_board_context(m.get("content") or m.get("text") or "")} if m.get("role")=="user" else m) for m in (chat.get("messages") or [])]
            safe["attachments"]=[{k:a.get(k) for k in ("id","name","kind","mime","created_at","duration","audio_status","audio_language","visual_status","frames_sampled","frame_timestamps","warning") if a.get(k) is not None} for a in (chat.get("attachments") or [])]
            return jsonify(safe)
        if request.method=="DELETE":
            _save_user_chats([c for c in chats if str(c.get("id"))!=chat_id]); return jsonify({"ok":True})
        data=request.get_json(silent=True) or {}; title=str(data.get("title") or "").strip()
        if title:chat["title"]=title[:80];chat["updated_at"]=_now_iso();_save_user_chats(chats)
        return jsonify(chat)

    @app.route("/api/ai/knowledge/options")
    def api_ai_knowledge_options():
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        items=_read_ai_knowledge()
        return jsonify({"items":[{"id":x.get("id"),"title":x.get("title"),"tags":x.get("tags") or [],"tag_colors":x.get("tag_colors") or {},"source":x.get("source")} for x in items]})

    @app.route("/api/ai/chats/<chat_id>/files",methods=["POST"])
    @ai_serialized
    def api_ai_chat_file(chat_id):
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        from backend.database.repositories.ai_budget import admit
        if not admit(data_dir() / "ai_usage_budget.sqlite3", _ai_user_key(), "upload", 8, 100, 60):
            return jsonify(error="AI upload limit reached. Try again in a minute."),429,{"Retry-After":"60"}
        chats=_user_chats(); chat=next((c for c in chats if str(c.get("id"))==chat_id),None)
        if not chat:return jsonify({"error":"Chat not found"}),404
        if len(chat.get("attachments",[]))>=48:return jsonify({"error":"This chat has 48 files. Start a new chat or remove older files."}),400
        f=request.files.get("file")
        if not f or not f.filename:return jsonify({"error":"File is required"}),400
        try:name,parsed=_extract_ai_chat_file(f)
        except Exception as e:return jsonify({"error":str(e)}),400
        item={"id":uuid.uuid4().hex,"name":name,"created_at":_now_iso(),**parsed}
        chat.setdefault("attachments",[]).append(item);chat["updated_at"]=_now_iso();_save_user_chats(chats)
        return jsonify({"id":item["id"],"name":name,"kind":item.get("kind"),"mime":item.get("mime"),"audio_status":item.get("audio_status"),"audio_language":item.get("audio_language"),"visual_status":item.get("visual_status"),"frames_sampled":item.get("frames_sampled"),"frame_timestamps":item.get("frame_timestamps"),"duration":item.get("duration"),"warning":item.get("warning"),"processing_status":"ready"}),201

    @app.route("/api/ai/chats/<chat_id>/files/<file_id>",methods=["GET","DELETE"])
    @ai_serialized
    def api_ai_chat_file_delete(chat_id,file_id):
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        chats=_user_chats(); chat=next((c for c in chats if str(c.get("id"))==chat_id),None)
        if not chat:return jsonify({"error":"Chat not found"}),404
        item=next((x for x in (chat.get("attachments") or []) if str(x.get("id"))==file_id),None)
        if not item:return jsonify({"error":"File not found"}),404
        if request.method=="GET":
            if item.get("kind") in ("video","audio") and item.get("blob"):
                return send_file(chat_storage().blob_path(item["blob"]),mimetype=item.get("mime"),download_name=item.get("name"),conditional=True)
            item=chat_storage().hydrate(item)
            if item.get("kind")=="image" and item.get("data"):
                try:
                    raw=base64.b64decode(item["data"].split(",",1)[-1]); mime=item.get("mime") or "image/jpeg"
                    return Response(raw,mimetype=mime,headers={"Content-Disposition":'inline; filename="'+Path(item.get("name") or "image").name.replace('"','')+'"'})
                except Exception:return jsonify({"error":"Image unavailable"}),404
            if item.get("raw_b64"):
                raw=base64.b64decode(item["raw_b64"]); mime=item.get("mime") or "application/octet-stream"
                return Response(raw,mimetype=mime,headers={"Content-Disposition":'attachment; filename="'+Path(item.get("name") or "attachment").name.replace('"','')+'"'})
            return jsonify({"error":"Original file is unavailable for this older attachment"}),404
        chat["attachments"]=[x for x in (chat.get("attachments") or []) if str(x.get("id"))!=file_id];chat["updated_at"]=_now_iso();_save_user_chats(chats);return jsonify({"ok":True})

    @app.route("/api/ai/chats/<chat_id>/context",methods=["PATCH"])
    @ai_serialized
    def api_ai_chat_context(chat_id):
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        chats=_user_chats(); chat=next((c for c in chats if str(c.get("id"))==chat_id),None)
        if not chat:return jsonify({"error":"Chat not found"}),404
        data=request.get_json(silent=True) or {}; valid={str(x.get("id")) for x in _read_ai_knowledge()};ids=[]
        for x in data.get("knowledge_ids") or []:
            x=str(x)
            if x in valid and x not in ids:ids.append(x)
        chat["knowledge_ids"]=ids[:20];chat["updated_at"]=_now_iso();_save_user_chats(chats);return jsonify({"ok":True,"knowledge_ids":chat["knowledge_ids"]})

    @app.route("/api/ai/status")
    def api_ai_status():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        return jsonify({"configured":bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN),"model":KURTEX_AI_MODEL,"can_train":_ai_is_trainer(),"knowledge_count":len(_read_ai_knowledge()),"languages":["en","ro","ru","es"],"video_frame_sampling":True,"speech_configured":bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN)})


    def _ai_web_search(query, limit=5):
        return search_research(query,limit)


    @app.route('/api/ai/chats/<chat_id>/files/<file_id>/transcript',methods=['GET','PATCH','POST'])
    @ai_serialized
    def api_video_transcript(chat_id,file_id):
        chats=_user_chats();chat=next((c for c in chats if c.get('id')==chat_id),None)
        if not chat:return jsonify(error='Chat not found'),404
        item=next((a for a in chat.get('attachments',[]) if a.get('id')==file_id and a.get('kind') in ('video','audio')),None)
        if not item:return jsonify(error='Media not found'),404
        if request.method=='PATCH':
            data=request.get_json(silent=True) or {}
            item['transcript']=str(data.get('transcript','')).strip()[:16000]
            item['audio_status']='agent_corrected';item['warning']='';_save_user_chats(chats)
        elif request.method=='POST':
            audio_ref=item.get('audio_blob') or (item.get('blob') if item.get('kind')=='audio' else None)
            if not audio_ref:return jsonify(error='No audio is available. Type the driver explanation instead.'),400
            try:
                result=transcribe_audio_with_metadata(chat_storage().blob_path(audio_ref).read_bytes())
                item['transcript']=result['text'];item['audio_language']=result.get('language') or ''
            except Exception:return jsonify(error='Speech transcription failed. Please try again or enter the explanation.'),503
            item['audio_status']='transcribed' if item['transcript'] else 'no_speech';item['warning']='';_save_user_chats(chats)
        return jsonify(transcript=item.get('transcript',''),audio_status=item.get('audio_status'),audio_language=item.get('audio_language',''),warning=item.get('warning',''))

    return (
        _ai_user_key,
        _user_chats,
        _save_user_chats,
        _chat_title,
        _now_iso,
        api_ai_chats,
        api_ai_chat_item,
        api_ai_knowledge_options,
        api_ai_chat_file,
        api_ai_chat_file_delete,
        api_ai_chat_context,
        api_ai_status,
        _ai_web_search,
        api_video_transcript,
    )
