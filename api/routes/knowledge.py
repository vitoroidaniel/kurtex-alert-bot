"""knowledge: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import csv
import hashlib
import io
import json
import re
import secrets
import uuid
from datetime import datetime
from pathlib import Path
from threading import Lock
from functools import wraps
from backend.ai.maintenance_ai import tokens
from backend.ai.maintenance_ai import COMPONENTS
from backend.core.app_time import chicago_now
from flask import jsonify
from flask import request
from flask import session
from flask import send_file


def register_knowledge(*,
    app,
    logger,
    chat_storage,
    fleet_knowledge_storage,
    path_ai_knowledge_file,
    path_knowledge_file,
    is_testing,
    load_cases,
    _ai_clip,
    _ai_user_key,
    _now_iso,
):
    _ai_knowledge_write_lock = Lock()

    def _knowledge_serialized(fn):
        """Serialize knowledge mutations across threads and Railway workers."""
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not session.get("user") or not _ai_is_trainer() or request.method in ("GET", "HEAD"):
                return fn(*args, **kwargs)
            with _ai_knowledge_write_lock:
                path_ai_knowledge_file().parent.mkdir(parents=True, exist_ok=True)
                with path_ai_knowledge_file().with_suffix(".lock").open("a") as lock_file:
                    try:
                        import fcntl
                    except ImportError:
                        fcntl = None
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    try:
                        return fn(*args, **kwargs)
                    finally:
                        if fcntl is not None:
                            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        return wrapped

    def _ai_is_trainer():
        user=session.get("user") or {}
        return isinstance(user,dict) and user.get("role","agent") == "developer"

    def _read_ai_knowledge(strict=False):
        try:
            if path_ai_knowledge_file().exists():
                data=json.loads(path_ai_knowledge_file().read_text(encoding="utf-8"))
                if not isinstance(data,list):
                    raise ValueError("Knowledge library is not a list")
                return data
        except Exception as e:
            logger.warning("AI knowledge read failed: %s",e)
            if strict:
                raise
        return []

    def _knowledge_original_path(item_id):
        if not re.fullmatch(r"[0-9a-f]{32}", str(item_id)):
            raise ValueError("Invalid knowledge ID")
        return path_ai_knowledge_file().parent / "ai_knowledge_originals" / str(item_id)

    def _save_knowledge_original(item, raw, ext, filename):
        path=_knowledge_original_path(item["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp=path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        tmp.replace(path)
        item.update({"has_original":True,"file_ext":ext,"original_name":Path(filename).name[:240],
                     "file_sha256":hashlib.sha256(raw).hexdigest(),"file_size":len(raw)})

    @app.route("/api/ai/knowledge/<item_id>/original")
    def api_ai_knowledge_original(item_id):
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if not _ai_is_trainer():return jsonify(error="forbidden"),403
        item=next((x for x in _read_ai_knowledge() if str(x.get("id"))==item_id),None)
        if not item or not item.get("has_original"):return jsonify(error="Original unavailable; re-upload the source document."),404
        try:path=_knowledge_original_path(item_id)
        except ValueError:return jsonify(error="Not found"),404
        if not path.is_file():return jsonify(error="Original file unavailable."),404
        ext=item.get("file_ext")
        inline=ext==".pdf" and request.args.get("download")!="1"
        result=send_file(path, mimetype="application/pdf" if inline else "application/octet-stream",
                         as_attachment=not inline, download_name=item.get("original_name") or "reference",
                         conditional=True, max_age=0)
        result.headers["Cache-Control"]="private, no-store"
        result.headers["X-Content-Type-Options"]="nosniff"
        return result

    def _write_ai_knowledge(items):
        path_ai_knowledge_file().parent.mkdir(parents=True,exist_ok=True)
        tmp=path_ai_knowledge_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(items,ensure_ascii=False,indent=2),encoding="utf-8"); tmp.replace(path_ai_knowledge_file())

    def _ai_chat_history_matches(query,limit=6):
        """Retrieve relevant prior maintenance conversations across users as untrusted experience.

        Owners are intentionally not exposed to the model. Old assistant answers are evidence of
        prior troubleshooting only and never become approved repair guidance automatically.
        """
        wanted=tokens(query)
        if not wanted:return []
        ranked=[]
        for _owner,chats in chat_storage().all_chats():
            for chat in chats:
                messages=chat.get("messages") or []
                for i,message in enumerate(messages):
                    if message.get("role")!="user":continue
                    question=str(message.get("content") or "")
                    answer=next((str(m.get("content") or "") for m in messages[i+1:i+3] if m.get("role")=="assistant"),"")
                    hay=question+" "+answer
                    overlap=wanted & tokens(hay)
                    if not overlap:continue
                    score=sum(3 if t in COMPONENTS else 1 for t in overlap)
                    ranked.append((score,str(chat.get("updated_at") or chat.get("created_at") or ""),{
                        "conversation":_ai_clip(chat.get("title") or "Maintenance conversation",120),
                        "question":_ai_clip(question,900),
                        "prior_ai_answer":_ai_clip(answer,1400),
                        "evidence_quality":"historical chat - unverified"
                    }))
        ranked.sort(key=lambda x:(-x[0],x[1]),reverse=False)
        return [x[2] for x in ranked[:limit]]

    def _ai_knowledge_matches(query,limit=12):
        items=_read_ai_knowledge(); q=tokens(query)
        if not q:
            return []
        scored=[]
        for x in items:
            txt=(str(x.get("title") or "")+" "+str(x.get("content") or "")[:20000]+" "+" ".join(x.get("tags") or [])).lower()
            sc=sum(1 for w in q if w in txt)
            if sc>0:
                scored.append((sc, x.get("updated_at") or x.get("created_at") or "", x))
        scored.sort(key=lambda t:(t[0],t[1]),reverse=True)
        return [t[2] for t in scored[:limit]]

    @app.route("/api/ai/knowledge",methods=["GET","POST"])
    @_knowledge_serialized
    def api_ai_knowledge():
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        if not _ai_is_trainer():return jsonify({"error":"forbidden"}),403
        try:
            items=_read_ai_knowledge(strict=True)
        except Exception:
            return jsonify(error="Knowledge library is unavailable; no changes were saved."),503
        if request.method=="GET":
            return jsonify({"items":sorted(items,key=lambda x:x.get("updated_at") or x.get("created_at") or "",reverse=True),
                            "case_count":len([c for c in load_cases() if not is_testing(c)])})
        data=request.get_json(silent=True) or {}; content=str(data.get("content") or "").strip()[:50000]
        if not content:return jsonify({"error":"Knowledge content is required"}),400
        now=_now_iso()
        item={"id":uuid.uuid4().hex,"title":str(data.get("title") or "Maintenance knowledge")[:120],
              "content":content, "tags":[str(x)[:50] for x in (data.get("tags") or []) if str(x).strip()][:12],
              "tag_colors":{str(k)[:50]:str(v) for k,v in (data.get("tag_colors") or {}).items() if str(v) in {"red","orange","yellow","green","blue","purple","teal","gray"}},
              "source":"manual","created_at":now,"updated_at":now,"created_by":_ai_user_key()}
        items.append(item); _write_ai_knowledge(items); return jsonify(item),201

    @app.route("/api/ai/knowledge/upload",methods=["POST"])
    @_knowledge_serialized
    def api_ai_knowledge_upload():
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        if not _ai_is_trainer():return jsonify({"error":"forbidden"}),403
        f=request.files.get("file")
        if not f or not f.filename:return jsonify({"error":"File is required"}),400
        ext=Path(f.filename).suffix.lower()
        if ext not in (".txt",".md",".csv",".json",".pdf",".docx",".xlsx"):
            return jsonify({"error":"Use TXT, MD, CSV, JSON, PDF, DOCX or XLSX"}),400
        raw=f.read(5_000_001)
        if len(raw)>5_000_000:return jsonify({"error":"File is too large (5 MB max)"}),400
        if not raw:return jsonify(error="The selected file is empty."),400
        digest=hashlib.sha256(raw).hexdigest()
        try:
            items=_read_ai_knowledge(strict=True)
        except Exception:
            return jsonify(error="Knowledge library is unavailable; no changes were saved."),503
        existing=next((x for x in items if x.get("source")=="file" and x.get("file_sha256")==digest),None)
        if existing:
            if not existing.get("has_original") or not _knowledge_original_path(existing["id"]).is_file():
                _save_knowledge_original(existing,raw,ext,f.filename)
                _write_ai_knowledge(items)
            return jsonify({**existing,"duplicate":True}),200
        truncated=False
        try:
            if ext in (".txt",".md",".csv",".json"):
                try: content=raw.decode("utf-8")
                except UnicodeDecodeError: content=raw.decode("latin-1")
            elif ext==".pdf":
                from pypdf import PdfReader
                reader=PdfReader(io.BytesIO(raw))
                truncated=len(reader.pages)>100
                content="\n".join((page.extract_text() or "") for page in reader.pages[:100])
            elif ext==".docx":
                from docx import Document
                doc=Document(io.BytesIO(raw))
                parts=[p.text for p in doc.paragraphs]
                for table in doc.tables:
                    for row in table.rows:
                        parts.append(" | ".join(cell.text for cell in row.cells))
                content="\n".join(parts)
            else:
                from openpyxl import load_workbook
                wb=load_workbook(io.BytesIO(raw),read_only=True,data_only=True); rows=[]; size=0
                try:
                    truncated=len(wb.worksheets)>30
                    for ws in wb.worksheets[:30]:
                        label="SHEET: "+ws.title
                        rows.append(label); size+=len(label)+1
                        for row in ws.iter_rows(values_only=True):
                            vals=[str(v) for v in row if v is not None]
                            if not vals:continue
                            line=" | ".join(vals)
                            rows.append(line[:150001]); size+=len(line)+1
                            if size>150000:
                                truncated=True
                                break
                        if size>150000:break
                    content="\n".join(rows)
                finally:
                    wb.close()
        except Exception as exc:
            logger.warning("Knowledge file extraction failed: %s",exc);return jsonify({"error":"Could not extract readable content from this file"}),400
        content=content.strip()
        if not content:return jsonify({"error":"No readable text was found in this file"}),400
        now=datetime.now().astimezone().isoformat(timespec="seconds")
        truncated=truncated or len(content)>150000
        item={"id":uuid.uuid4().hex,"title":Path(f.filename).name[:120],"content":content[:150000],
              "file_sha256":digest,"file_size":len(raw),"truncated":truncated,
              "tags":["uploaded",ext.lstrip(".")],"source":"file","created_at":now,"updated_at":now,"created_by":_ai_user_key()}
        legacy=next((x for x in items if x.get("source")=="file" and not x.get("has_original")
                     and x.get("title")==item["title"] and x.get("content")==item["content"]
                     and re.fullmatch(r"[0-9a-f]{32}",str(x.get("id","")))),None)
        if legacy:
            _save_knowledge_original(legacy,raw,ext,f.filename)
            legacy["truncated"]=truncated
            _write_ai_knowledge(items)
            return jsonify({**legacy,"duplicate":True}),200
        _save_knowledge_original(item,raw,ext,f.filename)
        items.append(item); _write_ai_knowledge(items); return jsonify(item),201

    @app.route("/api/ai/knowledge/<item_id>",methods=["PUT","DELETE"])
    @_knowledge_serialized
    def api_ai_knowledge_delete(item_id):
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        if not _ai_is_trainer():return jsonify({"error":"forbidden"}),403
        try:
            items=_read_ai_knowledge(strict=True)
        except Exception:
            return jsonify(error="Knowledge library is unavailable; no changes were saved."),503
        item=next((x for x in items if str(x.get("id"))==item_id),None)
        if not item:return jsonify({"error":"Not found"}),404
        if request.method=="PUT":
            data=request.get_json(silent=True) or {}
            content=str(data.get("content") if "content" in data else item.get("content") or "").strip()[:120000]
            if not content:return jsonify({"error":"Knowledge content is required"}),400
            item["title"]=str(data.get("title") if "title" in data else item.get("title") or "Maintenance knowledge").strip()[:120]
            item["content"]=content
            if "tags" in data:item["tags"]=[str(x).strip()[:50] for x in (data.get("tags") or []) if str(x).strip()][:12]
            if "tag_colors" in data:item["tag_colors"]={str(k)[:50]:str(v) for k,v in (data.get("tag_colors") or {}).items() if str(v) in {"red","orange","yellow","green","blue","purple","teal","gray"}}
            item["updated_at"]=_now_iso()
            _write_ai_knowledge(items);return jsonify(item)
        new=[x for x in items if str(x.get("id"))!=item_id]
        _write_ai_knowledge(new)
        if item.get("has_original"):
            try:_knowledge_original_path(item_id).unlink(missing_ok=True)
            except (OSError,ValueError):logger.warning("Could not remove original knowledge file %s",item_id)
        return jsonify({"ok":True})


    @app.route("/api/ai/fleet-knowledge",methods=["GET","POST"])
    def api_fleet_knowledge():
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if not _ai_is_trainer():return jsonify(error="forbidden"),403
        if request.method=="POST":
            result=fleet_knowledge_storage().ingest_cases([c for c in load_cases() if not is_testing(c)])
            return jsonify(ok=True,stats=fleet_knowledge_storage().stats(),**result)
        return jsonify(fleet_knowledge_storage().stats())

    @app.route("/api/ai/fleet-knowledge/import-csv",methods=["POST"])
    def api_fleet_knowledge_csv():
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if not _ai_is_trainer():return jsonify(error="forbidden"),403
        upload=request.files.get("file")
        if not upload or not (upload.filename or "").lower().endswith(".csv"):return jsonify(error="Choose a CSV file."),400
        raw=upload.read(25*1024*1024+1)
        if len(raw)>25*1024*1024:return jsonify(error="CSV is larger than 25 MB."),413
        try:text=raw.decode("utf-8-sig")
        except UnicodeDecodeError:return jsonify(error="CSV must be UTF-8 encoded."),400
        reader=csv.DictReader(io.StringIO(text))
        headers={str(k or "").strip().lower() for k in (reader.fieldnames or [])}
        if "id" not in headers or not headers.intersection({"status","description","issue_text","notes","report_data","report_text"}):
            return jsonify(error="Not a historical case export. Use reference documents for ordinary CSV files."),400
        rows=[]
        invalid=0
        try:
            for row in reader:
                # Accept both Kurtex full export field names and the older friendly headers.
                normalized={str(k or "").strip():v for k,v in row.items()}
                aliases={"ID":"id","Reported By":"driver_name","Group":"group_name","Assigned To":"agent_name",
                  "Status":"status","Opened":"opened_at","Closed":"closed_at","Description":"description","Notes":"notes"}
                for old,new_key in aliases.items():
                    if old in normalized and new_key not in normalized:normalized[new_key]=normalized[old]
                for key in ("report_data","media"):
                    if isinstance(normalized.get(key),str) and normalized[key].strip().startswith(("{","[")):
                        try:normalized[key]=json.loads(normalized[key])
                        except Exception:pass
                if str(normalized.get("id") or "").strip():rows.append(normalized)
                elif any(str(v or "").strip() for v in normalized.values()):invalid+=1
        except csv.Error:
            return jsonify(error="Malformed CSV file."),400
        if not rows:
            return jsonify(error="No valid historical cases found in this CSV."),400
        result=fleet_knowledge_storage().ingest_cases(rows)
        return jsonify(ok=True,rows=len(rows),invalid_rows=invalid,stats=fleet_knowledge_storage().stats(),**result)


    # в”Ђв”Ђ HTML pages в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ







    def _read_knowledge():
        try:
            x=json.loads(path_knowledge_file().read_text(encoding="utf-8")) if path_knowledge_file().exists() else []
            return x if isinstance(x,list) else []
        except Exception: return []
    def _write_knowledge(items):
        tmp=path_knowledge_file().with_suffix('.tmp'); tmp.write_text(json.dumps(items,ensure_ascii=False,indent=2),encoding='utf-8'); tmp.replace(path_knowledge_file())

    @app.route("/api/knowledge_notes",methods=["GET","POST"])
    def api_knowledge_notes():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        items=_read_knowledge()
        if request.method=="GET":
            part=request.args.get("part","").strip().lower()
            if part: items=[x for x in items if (x.get("part") or "").lower()==part]
            return jsonify({"items":items[-50:][::-1]})
        data=request.get_json(silent=True) or {}; note=str(data.get("note") or "").strip()[:1500]; part=str(data.get("part") or "").strip()[:120]
        if not note: return jsonify({"error":"Note is required"}),400
        u=session.get("user") or {}; author=(u.get("first_name") or u.get("name") or u.get("username") or "Agent") if isinstance(u,dict) else str(u); item={"id":secrets.token_hex(6),"part":part,"note":note,"author":author,"created":chicago_now().strftime("%Y-%m-%d %H:%M")}
        items.append(item); _write_knowledge(items[-1000:]); return jsonify(item),201

    @app.route("/api/knowledge_notes/<note_id>",methods=["PUT","DELETE"])
    def api_knowledge_note_item(note_id):
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        items=_read_knowledge(); idx=next((i for i,x in enumerate(items) if str(x.get("id"))==str(note_id)),None)
        if idx is None: return jsonify({"error":"not found"}),404
        if request.method=="DELETE":
            deleted=items.pop(idx); _write_knowledge(items); return jsonify({"ok":True,"id":deleted.get("id")})
        data=request.get_json(silent=True) or {}; note=str(data.get("note") or "").strip()[:1500]
        if not note: return jsonify({"error":"Note is required"}),400
        u=session.get("user") or {}; author=(u.get("first_name") or u.get("name") or u.get("username") or "Agent") if isinstance(u,dict) else str(u)
        items[idx]["note"]=note; items[idx]["updated"]=chicago_now().strftime("%Y-%m-%d %H:%M"); items[idx]["updated_by"]=author
        _write_knowledge(items); return jsonify(items[idx])

    return (
        _ai_knowledge_write_lock,
        _knowledge_serialized,
        _ai_is_trainer,
        _read_ai_knowledge,
        _knowledge_original_path,
        _save_knowledge_original,
        api_ai_knowledge_original,
        _write_ai_knowledge,
        _ai_chat_history_matches,
        _ai_knowledge_matches,
        api_ai_knowledge,
        api_ai_knowledge_upload,
        api_ai_knowledge_delete,
        api_fleet_knowledge,
        api_fleet_knowledge_csv,
        _read_knowledge,
        _write_knowledge,
        api_knowledge_notes,
        api_knowledge_note_item,
    )
