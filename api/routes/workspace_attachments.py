"""Live Board attachment endpoints, registered with existing actor checks.
File storage and metadata transactions remain unchanged.
"""
import re
import uuid
from pathlib import Path
from flask import Response, jsonify, request, send_file, redirect
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.utils import secure_filename
from backend.storage import attachment_bucket, case_store, photo_small
from backend.storage.case_store import is_maintenance_report, workspace_attachment_lookup, workspace_attachment_write

def register(server, _data_dir, _workspace_actor, _workspace_actor_read):
    app=server.app
    logger=server.logger

    _ALLOWED_UPLOAD_EXTS = {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
        ".pdf", ".txt", ".csv", ".tsv", ".json", ".log",
        ".doc", ".docx", ".mp4", ".mov", ".webm",
    }

    def _read_validated_upload(file_obj):
        if not file_obj or not file_obj.filename:
            return None, (jsonify({"error": "Select a file."}), 400)
        name = secure_filename(file_obj.filename)[:160]
        extension = Path(name).suffix.lower()
        if extension not in _ALLOWED_UPLOAD_EXTS:
            return None, (jsonify({"error": "Unsupported file type."}), 400)
        limit = (50 if extension in (".mp4", ".mov", ".webm") else 15) * 1024 * 1024
        content = file_obj.stream.read(limit + 1)
        if len(content) > limit:
            return None, (jsonify({"error": f"File exceeds {limit // (1024 * 1024)} MB."}), 413)
        return (name, extension, content), None

    def _direct_upload_signer():
        return URLSafeTimedSerializer(app.secret_key, salt="workspace-upload-v1")

    @app.route("/api/workspace/cases/<case_id>/attachments/direct/start", methods=["POST"])
    def api_workspace_direct_start(case_id):
        actor, error = _workspace_actor()
        if error:
            return error
        if not attachment_bucket.direct_enabled():
            return jsonify({"available": False})
        case=case_store.get_case(case_id)
        if not case or not is_maintenance_report(case):
            return jsonify({"error":"Case not found."}),404
        if case.get("status") not in ("open","assigned","reported") or case.get("closed_at") or ((case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer"):
            return jsonify({"error":"This case cannot accept attachments."}),403
        data=request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify({"error":"Invalid attachment request."}),400
        name=secure_filename(str(data.get("name") or ""))[:160]
        ext=Path(name).suffix.lower()
        size=data.get("size")
        sha=str(data.get("sha256") or "").lower()
        limit=(50 if ext in (".mp4",".mov",".webm") else 15)*1024*1024
        category=str(data.get("category") or "attachment").lower()
        proof_type=str(data.get("proof_type") or "invoice").lower()
        if ext not in _ALLOWED_UPLOAD_EXTS or type(size) is not int or not 0<size<=limit or not re.fullmatch(r"[0-9a-f]{64}",sha):
            return jsonify({"error":"Invalid file size, type or checksum."}),400
        if category not in ("attachment","proof") or (category=="proof" and proof_type not in ("invoice","repair_proof","receipt","other")):
            return jsonify({"error":"Invalid document category."}),400
        upload_id=uuid.uuid4().hex
        try:
            url=attachment_bucket.signed_upload(upload_id,size)
        except Exception:
            logger.warning("Direct upload signing unavailable",exc_info=True)
            return jsonify({"available":False})
        claims={"id":upload_id,"case":case_id,"actor":str(actor["id"]),"name":name,"extension":ext,"size":size,"sha256":sha,"category":category,"proof_type":proof_type,"description":str(data.get("description") or "")[:500]}
        return jsonify({"available":True,"url":url,"token":_direct_upload_signer().dumps(claims)})

    @app.route("/api/workspace/cases/<case_id>/attachments/direct/finish", methods=["POST"])
    def api_workspace_direct_finish(case_id):
        actor,error=_workspace_actor()
        if error:return error
        if not attachment_bucket.direct_enabled():
            return jsonify({"error":"Direct uploads disabled."}),503
        data=request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify({"error":"Invalid attachment request."}),400
        try:
            claims=_direct_upload_signer().loads(str(data.get("token") or ""),max_age=1800)
        except (BadSignature,SignatureExpired):
            return jsonify({"error":"Upload session expired."}),400
        if claims.get("case")!=case_id or claims.get("actor")!=str(actor["id"]):
            return jsonify({"error":"Upload belongs to another session."}),403
        upload_id=claims["id"]
        case=case_store.get_case(case_id)
        if not case or not is_maintenance_report(case):
            return jsonify({"error":"Case not found."}),404
        existing=next((a for a in case.get("workspace_attachments",[]) if a.get("id")==upload_id),None)
        if existing and str(existing.get("uploaded_by_id"))==str(actor["id"]):
            return jsonify({"ok":True,"id":upload_id,"category":existing.get("category"),"duplicate":True})
        if case.get("status") not in ("open","assigned","reported") or case.get("closed_at") or ((case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer"):
            return jsonify({"error":"This case cannot accept attachments."}),403
        try:
            filename=upload_id+claims["extension"]
            attachment_bucket.key(case_id,filename)
            folder=_data_dir()/"workspace_uploads"/case_id
            folder.mkdir(parents=True,exist_ok=True)
            path=folder/filename
            attachment_bucket.fetch_staged(upload_id,claims["size"],claims["sha256"],path)
            metadata={"id":upload_id,"blob_id":upload_id,"name":claims["name"],"extension":claims["extension"],"size":claims["size"],"category":claims["category"],"description":claims["description"],"version_num":1,"versions":[],"created_at":server._now_iso(),"uploaded_by":actor.get("name",""),"uploaded_by_id":str(actor["id"])}
            if claims["category"]=="proof":metadata["proof_type"]=claims["proof_type"]
            workspace_attachment_write(actor,case_id,attachment=metadata)
            attachment_bucket.enqueue_mirror(case_id,path)
            return jsonify({"ok":True,"id":upload_id,"category":claims["category"]})
        except (PermissionError,LookupError,ValueError) as exc:
            return jsonify({"error":str(exc)}),400
        except Exception:
            logger.exception("Direct upload completion failed")
            return jsonify({"error":"Unable to verify upload. Retry completion."}),503

    @app.route("/api/workspace/cases/<case_id>/attachments", methods=["POST"])
    def api_workspace_attachment_upload(case_id):
        actor, error = _workspace_actor()
        if error:
            return error
        parsed, upload_err = _read_validated_upload(request.files.get("file"))
        if upload_err:
            return upload_err
        name, extension, content = parsed
        category = str(request.form.get("category") or "attachment").strip().lower()
        if category not in ("attachment", "proof"):
            return jsonify({"error": "Invalid document category."}), 400
        proof_type = str(request.form.get("proof_type") or "invoice").strip().lower()
        if category == "proof" and proof_type not in ("invoice", "repair_proof", "receipt", "other"):
            return jsonify({"error": "Invalid proof type."}), 400
        description = str(request.form.get("description") or "").strip()[:500]
        attachment_id = uuid.uuid4().hex
        folder = _data_dir() / "workspace_uploads" / case_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (attachment_id + extension)
        try:
            path.write_bytes(content)
            metadata = {
                "id": attachment_id,
                "blob_id": attachment_id,
                "name": name,
                "size": len(content),
                "extension": extension,
                "category": category,
                "description": description,
                "version_num": 1,
                "versions": [],
                "created_at": server._now_iso(),
                "uploaded_by": actor.get("name", ""),
                "uploaded_by_id": str(actor["id"]),
            }
            if category == "proof":
                metadata["proof_type"] = proof_type
            workspace_attachment_write(actor, case_id, attachment=metadata)
            attachment_bucket.enqueue_mirror(case_id, path)
            return jsonify({"ok": True, "id": attachment_id, "category": category})
        except (LookupError, PermissionError, ValueError) as exc:
            path.unlink(missing_ok=True)
            return jsonify({"error": str(exc)}), 403
        except Exception:
            path.unlink(missing_ok=True)
            logger.exception("Attachment upload failed")
            return jsonify({"error": "Unable to save attachment."}), 503

    _INLINE_MIMES = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".svg": "image/svg+xml",
        ".mp4": "video/mp4",
        ".webm": "video/webm",
        ".mov": "video/quicktime",
        ".csv": "text/csv; charset=utf-8",
        ".tsv": "text/tab-separated-values; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".log": "text/plain; charset=utf-8",
        ".json": "application/json; charset=utf-8",
    }

    @app.route("/api/workspace/cases/<case_id>/attachments/<attachment_id>", methods=["GET", "PATCH", "DELETE"])
    def api_workspace_attachment_file(case_id, attachment_id):
        if request.method in ("DELETE", "PATCH"):
            actor, error = _workspace_actor()
            if error:
                return error
        else:
            actor, error = _workspace_actor_read()
            if error:
                return error
        try:
            if request.method == "PATCH":
                data = request.get_json(silent=True)
                if not isinstance(data,dict):return jsonify({"error":"Invalid attachment request."}),400
                patch_fields = {}
                for k in ("name", "description", "category", "proof_type"):
                    if k in data:
                        patch_fields[k] = data[k]
                if not patch_fields:
                    return jsonify({"error": "Provide fields to update."}), 400
                updated = workspace_attachment_write(
                    actor,
                    case_id,
                    update_id=attachment_id,
                    updates=patch_fields,
                )
                return jsonify({"ok": True, "attachment": updated})
            case, item = workspace_attachment_lookup(case_id, attachment_id)
            if (
                request.method == "DELETE"
                and bool(case.get("is_test") or case.get("is_testing"))
                and str(actor.get("role") or "").lower() != "developer"
            ):
                return jsonify({"error": "This case is marked as Test and is read-only for non-developers."}), 403
            if (
                request.method == "DELETE"
                and actor["role"] not in ("developer", "super_admin")
                and str(item.get("uploaded_by_id")) != str(actor["id"])
            ):
                return jsonify({"error": "Only the uploading agent may delete this attachment."}), 403
            folder = _data_dir() / "workspace_uploads" / case_id
            blob_id = str(item.get("blob_id") or attachment_id)
            path = folder / (blob_id + str(item.get("extension") or ""))
            if request.method == "DELETE":
                workspace_attachment_write(actor, case_id, remove_id=attachment_id)
                path.unlink(missing_ok=True)
                for ver in item.get("versions") or []:
                    if isinstance(ver, dict) and ver.get("blob_id"):
                        vpath = folder / (str(ver["blob_id"]) + str(ver.get("extension") or ""))
                        vpath.unlink(missing_ok=True)
                return jsonify({"ok": True})
            ext = str(item.get("extension") or "").lower()
            inline = request.args.get("inline") == "1"
            mime = _INLINE_MIMES.get(ext, "application/octet-stream") if inline else "application/octet-stream"
            if request.args.get("storage") in ("original", "thumbnail", "preview"):
                thumbnail = request.args.get("storage") == "thumbnail"
                preview = request.args.get("storage") == "preview"
                url = attachment_bucket.signed_read(case_id,path.name,mime,item["name"],thumbnail=thumbnail,preview=preview,inline=inline)
                if request.args.get("redirect")=="1":
                    if url:return redirect(url,code=302)
                    if (thumbnail or preview) and ext not in attachment_bucket.IMAGE_EXT:return jsonify({"error":"Preview not yet available."}),404
                else:return jsonify({"url":url,"available":bool(url),"expires_in":(180 if thumbnail or preview else 900) if url else 0})
            if not path.is_file():
                return jsonify({"error": "File unavailable."}), 404
            if request.args.get("thumb") == "1" and ext in photo_small.TYPES:
                data = photo_small.small(path)
                if data:
                    return Response(data, mimetype="image/webp")
            return send_file(path, as_attachment=not inline, download_name=item["name"], mimetype=mime)
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.route("/api/workspace/cases/<case_id>/attachments/<attachment_id>/versions", methods=["POST"])
    def api_workspace_attachment_new_version(case_id, attachment_id):
        actor, error = _workspace_actor()
        if error:
            return error
        parsed, upload_err = _read_validated_upload(request.files.get("file"))
        if upload_err:
            return upload_err
        name, extension, content = parsed
        blob_id = uuid.uuid4().hex
        folder = _data_dir() / "workspace_uploads" / case_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (blob_id + extension)
        try:
            path.write_bytes(content)
            updated = workspace_attachment_write(
                actor,
                case_id,
                new_version_id=attachment_id,
                version_meta={
                    "blob_id": blob_id,
                    "name": name,
                    "size": len(content),
                    "extension": extension,
                    "created_at": server._now_iso(),
                    "uploaded_by": actor.get("name", ""),
                    "uploaded_by_id": str(actor["id"]),
                },
            )
            attachment_bucket.enqueue_mirror(case_id, path)
            return jsonify({"ok": True, "attachment": updated})
        except (PermissionError, LookupError, ValueError) as exc:
            path.unlink(missing_ok=True)
            code = 403 if isinstance(exc, PermissionError) else (404 if isinstance(exc, LookupError) else 400)
            return jsonify({"error": str(exc)}), code
        except Exception:
            path.unlink(missing_ok=True)
            logger.exception("Attachment version upload failed")
            return jsonify({"error": "Unable to upload new file version."}), 503

    @app.route("/api/workspace/cases/<case_id>/attachments/<attachment_id>/versions/<version_id>", methods=["GET"])
    def api_workspace_attachment_version_file(case_id, attachment_id, version_id):
        actor, error = _workspace_actor_read()
        if error:
            return error
        try:
            _case, item = workspace_attachment_lookup(case_id, attachment_id)
            versions = item.get("versions") or []
            ver = next((v for v in versions if isinstance(v, dict) and str(v.get("id")) == str(version_id)), None)
            if not ver:
                return jsonify({"error": "Version not found."}), 404
            blob_id = str(ver.get("blob_id") or ver.get("id"))
            ext = str(ver.get("extension") or item.get("extension") or "").lower()
            path = _data_dir() / "workspace_uploads" / case_id / (blob_id + ext)
            inline = request.args.get("inline") == "1"
            mime = _INLINE_MIMES.get(ext, "application/octet-stream") if inline else "application/octet-stream"
            if request.args.get("storage") in ("original","thumbnail"):
                url=attachment_bucket.signed_read(case_id,path.name,mime,ver.get("name") or item["name"],thumbnail=request.args.get("storage")=="thumbnail",inline=inline)
                return jsonify({"url":url,"available":bool(url),"expires_in":180 if url else 0})
            if not path.is_file():
                return jsonify({"error": "Version file unavailable."}), 404
            return send_file(path, as_attachment=not inline, download_name=ver.get("name") or item["name"], mimetype=mime)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.route("/api/workspace/cases/<case_id>/attachments/bulk", methods=["POST"])
    def api_workspace_attachments_bulk(case_id):
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify({"error":"Invalid attachment request."}),400
        action = str(data.get("action") or "").strip().lower()
        raw_ids=data.get("ids")
        if not isinstance(raw_ids,list) or len(raw_ids)>100 or any(not isinstance(x,str) for x in raw_ids):
            return jsonify({"error":"Select up to 100 attachment IDs."}),400
        ids = list(dict.fromkeys(x.strip() for x in raw_ids if x.strip()))
        if action not in ("delete", "convert_to_proof", "convert_to_attachment") or not ids:
            return jsonify({"error": "Choose valid attachments and bulk action."}), 400
        proof_type = str(data.get("proof_type") or "invoice").strip().lower()
        processed = []
        skipped = []
        folder = _data_dir() / "workspace_uploads" / case_id
        for aid in ids:
            try:
                if action == "delete":
                    _case, item = workspace_attachment_lookup(case_id, aid)
                    workspace_attachment_write(actor, case_id, remove_id=aid)
                    blob_id = str(item.get("blob_id") or aid)
                    (folder / (blob_id + str(item.get("extension") or ""))).unlink(missing_ok=True)
                    for ver in item.get("versions") or []:
                        if isinstance(ver, dict) and ver.get("blob_id"):
                            (folder / (str(ver["blob_id"]) + str(ver.get("extension") or ""))).unlink(missing_ok=True)
                else:
                    target_cat = "proof" if action == "convert_to_proof" else "attachment"
                    workspace_attachment_write(
                        actor,
                        case_id,
                        update_id=aid,
                        updates={"category": target_cat, "proof_type": proof_type},
                    )
                processed.append(aid)
            except (PermissionError, LookupError, ValueError) as exc:
                skipped.append({"id": aid, "error": str(exc)})
        return jsonify({"ok": True, "processed": processed, "skipped": skipped})


    return api_workspace_direct_start, api_workspace_direct_finish, api_workspace_attachment_upload, api_workspace_attachment_file, api_workspace_attachment_new_version, api_workspace_attachment_version_file, api_workspace_attachments_bulk
