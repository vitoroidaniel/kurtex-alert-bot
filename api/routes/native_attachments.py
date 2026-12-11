"""Native attachment and invoice HTTP contracts backed by PostgreSQL and bucket originals."""
import hashlib
import mimetypes
import re
import uuid
from pathlib import Path

from flask import jsonify, redirect, request
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.utils import secure_filename
from backend.core.app_time import utc_now
from backend.infrastructure.postgres_workspace import is_maintenance_report

EXTS = frozenset((".png",".jpg",".jpeg",".gif",".webp",".svg",".pdf",".txt",".csv",".tsv",".json",".log",".doc",".docx",".mp4",".mov",".webm"))
VIDEO = frozenset((".mp4",".mov",".webm"))
# SVG is active content; serve originals as downloads, not executable inline pages.
INLINE = frozenset((".png",".jpg",".jpeg",".gif",".webp",".pdf",".txt",".csv",".tsv",".json",".log")) | VIDEO
PROOFS = frozenset(("invoice","repair_proof","receipt","other"))


def file_spec(name, size):
    name = secure_filename(str(name or ""))[:160]
    ext = Path(name).suffix.lower()
    if ext not in EXTS or type(size) is not int or size <= 0:
        raise ValueError("Invalid file type or size.")
    if size > (50 if ext in VIDEO else 15)*1024*1024:
        raise OverflowError("File exceeds the upload size limit.")
    return name,ext


def category_spec(data):
    category = str(data.get("category") or "attachment").strip().lower()
    proof = str(data.get("proof_type") or "invoice").strip().lower()
    if category not in ("attachment","proof") or (category=="proof" and proof not in PROOFS):
        raise ValueError("Invalid document category.")
    return category,proof


def register(app, *, cases, attachments, storage, actor_read, actor_write):
    def error_response(exc):
        code = 403 if isinstance(exc,PermissionError) else 404 if isinstance(exc,LookupError) else 413 if isinstance(exc,OverflowError) else 400
        return jsonify(error=str(exc)),code

    def case_for(case_id,actor,*,upload=False):
        case = cases.get(case_id)
        if not case or not is_maintenance_report(case):
            raise LookupError("Case not found.")
        if (case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer":
            raise PermissionError("Access denied.")
        if upload and (case.get("status") not in ("open","assigned","reported") or case.get("closed_at")):
            raise PermissionError("This case cannot accept attachments.")
        return case

    def item_for(case, ident):
        item = next((a for a in case.get("workspace_attachments",[]) if isinstance(a,dict) and a.get("id")==ident),None)
        if not item:
            raise LookupError("Attachment not found.")
        return item

    def read_file():
        file = request.files.get("file")
        if not file or not file.filename:
            raise ValueError("Select a file.")
        name,ext = file_spec(file.filename,1)
        limit = (50 if ext in VIDEO else 15)*1024*1024
        raw = file.stream.read(limit+1)
        file_spec(name,len(raw))
        return name,ext,raw

    def meta(actor,ident,name,ext,size):
        return {"blob_id":ident,"name":name,"extension":ext,"size":size,"created_at":utc_now().isoformat(),
                "uploaded_by":actor.get("name",""),"uploaded_by_id":str(actor["id"])}

    def commit_original(actor,case_id,ident,name,ext,raw,category,proof,description):
        storage.put_verified(case_id,ident+ext,raw)
        item = {**meta(actor,ident,name,ext,len(raw)),"id":ident,"category":category,
                "description":description,"version_num":1,"versions":[]}
        if category=="proof":
            item["proof_type"]=proof
        attachments.mutate(actor,case_id,attachment=item)
        return jsonify(ok=True,id=ident,category=category)

    def storage_failure():
        app.logger.exception("Native attachment operation failed")
        return jsonify(error="Attachment storage unavailable. Retry the operation."),503

    def signer():
        return URLSafeTimedSerializer(app.secret_key,salt="workspace-upload-v1")

    @app.post("/api/workspace/cases/<case_id>/attachments/direct/start")
    def api_native_attachment_direct_start(case_id):
        actor,error=actor_write()
        if error:return error
        if storage is None or not storage.direct_enabled():
            return jsonify(available=False)
        try:
            case_for(case_id,actor,upload=True)
            data=request.get_json(silent=True)
            if not isinstance(data,dict):raise ValueError("Invalid attachment request.")
            name,ext=file_spec(data.get("name"),data.get("size"))
            sha=str(data.get("sha256") or "").lower()
            if not re.fullmatch(r"[0-9a-f]{64}",sha):raise ValueError("Invalid checksum.")
            category,proof=category_spec(data)
            ident=uuid.uuid4().hex
            claims={"id":ident,"case":case_id,"actor":str(actor["id"]),"name":name,"extension":ext,"size":data["size"],
                    "sha256":sha,"category":category,"proof_type":proof,"description":str(data.get("description") or "")[:500]}
            return jsonify(available=True,url=storage.signed_upload(ident,data["size"]),token=signer().dumps(claims))
        except (PermissionError,LookupError,ValueError,OverflowError) as exc:return error_response(exc)
        except Exception:return storage_failure()

    @app.post("/api/workspace/cases/<case_id>/attachments/direct/finish")
    def api_native_attachment_direct_finish(case_id):
        actor,error=actor_write()
        if error:return error
        if storage is None or not storage.direct_enabled():return jsonify(error="Direct uploads disabled."),503
        try:
            data=request.get_json(silent=True)
            if not isinstance(data,dict):raise ValueError("Invalid attachment request.")
            try:claims=signer().loads(str(data.get("token") or ""),max_age=1800)
            except BadSignature:raise ValueError("Upload session expired.")
            if not isinstance(claims,dict) or claims.get("case")!=case_id or claims.get("actor")!=str(actor["id"]):
                raise PermissionError("Upload belongs to another session.")
            ident=claims["id"]
            case=case_for(case_id,actor)
            existing=next((a for a in case.get("workspace_attachments",[]) if a.get("id")==ident),None)
            if existing:
                if str(existing.get("uploaded_by_id"))!=str(actor["id"]):raise PermissionError("Access denied.")
                return jsonify(ok=True,id=ident,category=existing.get("category"),duplicate=True)
            case_for(case_id,actor,upload=True)
            name,ext=file_spec(claims["name"],claims["size"])
            if ext!=claims["extension"]:raise ValueError("Invalid file extension.")
            raw=storage.staged_bytes(ident,claims["size"],claims["sha256"])
            if len(raw)!=claims["size"] or hashlib.sha256(raw).hexdigest()!=claims["sha256"]:raise ValueError("Uploaded checksum mismatch.")
            return commit_original(actor,case_id,ident,name,ext,raw,claims["category"],claims["proof_type"],claims["description"])
        except (PermissionError,LookupError,ValueError,OverflowError) as exc:return error_response(exc)
        except Exception:return storage_failure()

    @app.post("/api/workspace/cases/<case_id>/attachments")
    def api_native_attachment_upload(case_id):
        actor,error=actor_write()
        if error:return error
        if storage is None:return jsonify(error="Attachment storage unavailable."),503
        try:
            case_for(case_id,actor,upload=True)
            name,ext,raw=read_file()
            category,proof=category_spec(request.form)
            return commit_original(actor,case_id,uuid.uuid4().hex,name,ext,raw,category,proof,str(request.form.get("description") or "").strip()[:500])
        except (PermissionError,LookupError,ValueError,OverflowError) as exc:return error_response(exc)
        except Exception:return storage_failure()

    def serve(case_id,item):
        if storage is None:return jsonify(error="Attachment storage unavailable."),503
        ext=str(item.get("extension") or "").lower()
        blob=str(item.get("blob_id") or item.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]+",blob) or ext not in EXTS:raise ValueError("Invalid attachment path.")
        inline=request.args.get("inline")=="1" and ext in INLINE
        mime=mimetypes.guess_type("file"+ext)[0] if inline else "application/octet-stream"
        kind=request.args.get("storage")
        thumbnail,preview=kind=="thumbnail",kind=="preview"
        url=storage.signed_read(case_id,blob+ext,mime or "application/octet-stream",str(item.get("name") or "File"),
                                thumbnail=thumbnail,preview=preview,inline=inline)
        if kind in ("original","thumbnail","preview") and request.args.get("redirect")!="1":
            return jsonify(url=url,available=bool(url),expires_in=(180 if thumbnail or preview else 900) if url else 0)
        if not url and preview and ext in (".png",".jpg",".jpeg",".gif",".webp"):
            url=storage.signed_read(case_id,blob+ext,mime or "application/octet-stream",str(item.get("name") or "File"),inline=inline)
        return redirect(url,302) if url else (jsonify(error="File unavailable."),404)

    @app.route("/api/workspace/cases/<case_id>/attachments/<attachment_id>",methods=["GET","PATCH","DELETE"])
    def api_native_attachment_file(case_id,attachment_id):
        actor,error=(actor_read() if request.method=="GET" else actor_write())
        if error:return error
        try:
            item=item_for(case_for(case_id,actor),attachment_id)
            if request.method=="GET":return serve(case_id,item)
            if request.method=="DELETE":
                attachments.mutate(actor,case_id,remove_id=attachment_id)
                return jsonify(ok=True)
            data=request.get_json(silent=True)
            if not isinstance(data,dict):raise ValueError("Invalid attachment request.")
            patch={key:data[key] for key in ("name","description","category","proof_type") if key in data}
            if not patch:raise ValueError("Provide fields to update.")
            return jsonify(ok=True,attachment=attachments.mutate(actor,case_id,update_id=attachment_id,updates=patch))
        except (PermissionError,LookupError,ValueError,OverflowError) as exc:return error_response(exc)
        except Exception:return storage_failure()

    @app.post("/api/workspace/cases/<case_id>/attachments/<attachment_id>/versions")
    def api_native_attachment_version(case_id,attachment_id):
        actor,error=actor_write()
        if error:return error
        if storage is None:return jsonify(error="Attachment storage unavailable."),503
        try:
            case=case_for(case_id,actor)
            item=item_for(case,attachment_id)
            if actor["role"] not in ("developer","super_admin") and str(actor["id"]) not in (str(item.get("uploaded_by_id")),str(case.get("agent_id"))):
                raise PermissionError("Access denied.")
            name,ext,raw=read_file()
            ident=uuid.uuid4().hex
            storage.put_verified(case_id,ident+ext,raw)
            return jsonify(ok=True,attachment=attachments.mutate(actor,case_id,new_version_id=attachment_id,version_meta=meta(actor,ident,name,ext,len(raw))))
        except (PermissionError,LookupError,ValueError,OverflowError) as exc:return error_response(exc)
        except Exception:return storage_failure()

    @app.get("/api/workspace/cases/<case_id>/attachments/<attachment_id>/versions/<version_id>")
    def api_native_attachment_version_file(case_id,attachment_id,version_id):
        actor,error=actor_read()
        if error:return error
        try:
            item=item_for(case_for(case_id,actor),attachment_id)
            version=next((v for v in item.get("versions",[]) if str(v.get("id"))==version_id),None)
            if not version:raise LookupError("Version not found.")
            return serve(case_id,version)
        except (PermissionError,LookupError,ValueError,OverflowError) as exc:return error_response(exc)
        except Exception:return storage_failure()

    @app.post("/api/workspace/cases/<case_id>/attachments/bulk")
    def api_native_attachment_bulk(case_id):
        actor,error=actor_write()
        if error:return error
        try:
            case_for(case_id,actor)
            data=request.get_json(silent=True)
            if not isinstance(data,dict):raise ValueError("Invalid attachment request.")
            ids=data.get("ids")
            action=data.get("action")
            if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(not isinstance(i,str) or not i.strip() for i in ids):
                raise ValueError("Select up to 100 attachment IDs.")
            if action not in ("delete","convert_to_proof","convert_to_attachment"):raise ValueError("Choose a valid bulk action.")
            processed,skipped=[],[]
            for ident in dict.fromkeys(ids):
                try:
                    if action=="delete":attachments.mutate(actor,case_id,remove_id=ident)
                    else:attachments.mutate(actor,case_id,update_id=ident,updates={"category":"proof" if action=="convert_to_proof" else "attachment","proof_type":data.get("proof_type") or "invoice"})
                    processed.append(ident)
                except (PermissionError,LookupError,ValueError) as exc:skipped.append({"id":ident,"error":str(exc)})
            return jsonify(ok=True,processed=processed,skipped=skipped)
        except (PermissionError,LookupError,ValueError) as exc:return error_response(exc)
        except Exception:return storage_failure()
