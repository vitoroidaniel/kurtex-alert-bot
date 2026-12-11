"""AI knowledge management routes with injected transactional document storage."""
import base64
import io
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from flask import jsonify, request, session
from backend.ai.knowledge_index import fingerprint, possible_conflicts
from backend.core.safe_office_upload import validate_office_archive


def register(app, logger, knowledge_index, _ai_is_trainer, _read_ai_knowledge, _edit_ai_knowledge, load_cases, is_testing, _now_iso, _ai_user_key, _cf_ai, *, sync_on_analytics=True):
    @app.route("/api/ai/knowledge/analytics",methods=["GET"])
    def api_ai_knowledge_analytics():
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if not _ai_is_trainer():return jsonify(error="forbidden"),403
        items=_read_ai_knowledge()
        if sync_on_analytics:knowledge_index.sync(items)
        return jsonify(**knowledge_index.stats(),review_flags=possible_conflicts(items),vision_enabled=os.getenv("KURTEX_KNOWLEDGE_VISION","0")=="1")

    @app.route("/api/ai/knowledge/reindex",methods=["POST"])
    def api_ai_knowledge_reindex():
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if not _ai_is_trainer():return jsonify(error="forbidden"),403
        try:
            knowledge_index.sync(_read_ai_knowledge())
            processed=knowledge_index.enrich(32)
            return jsonify(**knowledge_index.stats(),processed=processed)
        except Exception:
            logger.exception("Knowledge embedding batch failed")
            return jsonify(error="Embedding provider unavailable"),503

    @app.route("/api/ai/knowledge",methods=["GET","POST"])
    def api_ai_knowledge():
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        if not _ai_is_trainer():return jsonify({"error":"forbidden"}),403
        items=_read_ai_knowledge()
        if request.method=="GET":
            return jsonify({"items":sorted(items,key=lambda x:x.get("updated_at") or x.get("created_at") or "",reverse=True),
                            "case_count":len([c for c in load_cases() if not is_testing(c)])})
        data=request.get_json(silent=True)
        if not isinstance(data,dict) or not isinstance(data.get("tags",[]),list) or not isinstance(data.get("tag_colors",{}),dict):
            return jsonify(error="Invalid knowledge document"),400
        content=str(data.get("content") or "").strip()[:50000]
        if not content:return jsonify({"error":"Knowledge content is required"}),400
        now=_now_iso()
        item={"id":uuid.uuid4().hex,"title":str(data.get("title") or "Maintenance knowledge")[:120],
              "content":content, "tags":[str(x)[:50] for x in (data.get("tags") or []) if str(x).strip()][:12],
              "tag_colors":{str(k)[:50]:str(v) for k,v in (data.get("tag_colors") or {}).items() if str(v) in {"red","orange","yellow","green","blue","purple","teal","gray"}},
              "source":"manual","created_at":now,"updated_at":now,"created_by":_ai_user_key()}
        with _edit_ai_knowledge() as items:
            if any(fingerprint(x.get("content",""))==fingerprint(item["content"]) for x in items):return jsonify(error="Duplicate knowledge content"),409
            items.append(item)
        return jsonify(item),201

    @app.route("/api/ai/knowledge/upload",methods=["POST"])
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
        try:
            if ext in ('.docx','.xlsx'):validate_office_archive(raw,ext)
            if ext in (".txt",".md",".csv",".json"):
                try: content=raw.decode("utf-8")
                except UnicodeDecodeError: content=raw.decode("latin-1")
            elif ext==".pdf":
                from pypdf import PdfReader
                reader=PdfReader(io.BytesIO(raw)); parts=[]
                for page_no,page in enumerate(reader.pages[:100],1):
                    parts.append(f"PAGE {page_no}\n"+(page.extract_text() or ""))
                content="\n\n".join(parts)
                if os.getenv("KURTEX_KNOWLEDGE_VISION","0")=="1":
                    try:
                        import pypdfium2 as pdfium
                        doc=pdfium.PdfDocument(raw)
                        candidates=[i for i,p in enumerate(reader.pages[:100]) if len((p.extract_text() or "").strip())<100 or len(p.images)>0]
                        for i in candidates[:5]:
                            image=doc[i].render(scale=1.5).to_pil().convert("RGB")
                            image.thumbnail((1600,1600)); buffer=io.BytesIO(); image.save(buffer,format="JPEG",quality=85)
                            url="data:image/jpeg;base64,"+base64.b64encode(buffer.getvalue()).decode("ascii")
                            visual=_cf_ai([{"role":"user","content":"Transcribe readable text and describe only visible diagram labels and relationships. Do not infer hidden details, specifications, or procedures. Mark unreadable content."}],max_tokens=1000,temperature=0,images=[url])
                            if isinstance(visual,str) and visual.strip():parts[i]+="\nVISUAL EXTRACTION (unverified):\n"+visual
                        doc.close()
                        content="\n\n".join(parts)
                    except Exception as exc:logger.warning("PDF vision extraction unavailable: %s",type(exc).__name__)
            elif ext==".docx":
                from docx import Document
                doc=Document(io.BytesIO(raw)); content="\n".join(p.text for p in doc.paragraphs)
            else:
                from openpyxl import load_workbook
                wb=load_workbook(io.BytesIO(raw),read_only=True,data_only=True,keep_links=False); rows=[]
                chars=0
                try:
                    for ws in wb.worksheets[:30]:
                        rows.append("SHEET: "+ws.title);chars+=len(rows[-1])
                        # Ignore forged worksheet dimensions and cap total cells.
                        for row in ws.iter_rows(min_row=1,max_row=min(ws.max_row or 10000,10000),max_col=min(ws.max_column or 100,100),values_only=True):
                            vals=[str(v)[:4000] for v in row if v is not None]
                            if vals:
                                line=" | ".join(vals)[:max(0,150000-chars)]
                                rows.append(line);chars+=len(line)
                            if chars>=150000:break
                        if chars>=150000:break
                    content="\n".join(rows)
                finally:wb.close()
        except Exception as exc:
            logger.warning("Knowledge file extraction failed: %s",type(exc).__name__);return jsonify({"error":"Could not extract readable content from this file"}),400
        content=content.strip()
        if not content or (ext==".pdf" and not re.sub(r"PAGE \d+","",content).strip()):return jsonify({"error":"No readable text was found in this file"}),400
        now=datetime.now().astimezone().isoformat(timespec="seconds"); items=_read_ai_knowledge()
        item={"id":uuid.uuid4().hex,"title":Path(f.filename).name[:120],"content":content[:150000],
              "tags":["uploaded",ext.lstrip(".")],"source":"file","created_at":now,"updated_at":now,"created_by":_ai_user_key()}
        with _edit_ai_knowledge() as items:
            if any(fingerprint(x.get("content",""))==fingerprint(item["content"]) for x in items):return jsonify(error="Duplicate knowledge content"),409
            items.append(item)
        return jsonify(item),201

    @app.route("/api/ai/knowledge/<item_id>",methods=["PUT","DELETE"])
    def api_ai_knowledge_delete(item_id):
        if not session.get("user"):return jsonify({"error":"unauthorized"}),401
        if not _ai_is_trainer():return jsonify({"error":"forbidden"}),403
        with _edit_ai_knowledge() as items:
            item=next((x for x in items if str(x.get("id"))==item_id),None)
            if not item:return jsonify({"error":"Not found"}),404
            if request.method=="PUT":
                data=request.get_json(silent=True)
                if not isinstance(data,dict) or not isinstance(data.get("tags",[]),list) or not isinstance(data.get("tag_colors",{}),dict):
                    return jsonify(error="Invalid knowledge document"),400
                content=str(data.get("content") if "content" in data else item.get("content") or "").strip()[:120000]
                if not content:return jsonify({"error":"Knowledge content is required"}),400
                if any(str(x.get("id"))!=item_id and fingerprint(x.get("content",""))==fingerprint(content) for x in items):return jsonify(error="Duplicate knowledge content"),409
                item["title"]=str(data.get("title") if "title" in data else item.get("title") or "Maintenance knowledge").strip()[:120]
                item["content"]=content
                if "tags" in data:item["tags"]=[str(x).strip()[:50] for x in (data.get("tags") or []) if str(x).strip()][:12]
                if "tag_colors" in data:item["tag_colors"]={str(k)[:50]:str(v) for k,v in (data.get("tag_colors") or {}).items() if str(v) in {"red","orange","yellow","green","blue","purple","teal","gray"}}
                item["updated_at"]=_now_iso()
                return jsonify(item)
            new=[x for x in items if str(x.get("id"))!=item_id]
            items[:]=new; return jsonify({"ok":True})

    return (api_ai_knowledge_analytics, api_ai_knowledge_reindex, api_ai_knowledge, api_ai_knowledge_upload, api_ai_knowledge_delete,)
