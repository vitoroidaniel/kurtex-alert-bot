"""Live Board attachments: explicit request and domain dependencies."""
from __future__ import annotations
import csv
import json
import uuid
from pathlib import Path
from flask import jsonify
from flask import request
from flask import send_file
from werkzeug.utils import secure_filename


def register_attachments(*,
    app,
    logger,
    _now_iso,
    is_testing,
    workspace_attachment_lookup,
    workspace_attachment_write,
    _data_dir,
    _workspace_actor,
    _workspace_actor_read,
):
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
        from backend.storage.upload_stream import measure_upload, UploadTooLarge
        try:
            size = measure_upload(file_obj.stream, limit)
        except UploadTooLarge:
            return None, (jsonify({"error": f"File exceeds {limit // (1024 * 1024)} MB."}), 413)
        return (name, extension, file_obj.stream, size), None

    @app.route("/api/workspace/cases/<case_id>/attachments", methods=["POST"])
    def api_workspace_attachment_upload(case_id):
        actor, error = _workspace_actor()
        if error:
            return error
        parsed, upload_err = _read_validated_upload(request.files.get("file"))
        if upload_err:
            return upload_err
        name, extension, stream, size = parsed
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
            from backend.storage.upload_stream import save_upload
            save_upload(stream, path, size)
            metadata = {
                "id": attachment_id,
                "blob_id": attachment_id,
                "name": name,
                "size": size,
                "extension": extension,
                "category": category,
                "description": description,
                "version_num": 1,
                "versions": [],
                "created_at": _now_iso(),
                "uploaded_by": actor.get("name", ""),
                "uploaded_by_id": str(actor["id"]),
            }
            if category == "proof":
                metadata["proof_type"] = proof_type
            workspace_attachment_write(actor, case_id, attachment=metadata)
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
                data = request.get_json(silent=True) or {}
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
            if not path.is_file():
                return jsonify({"error": "File unavailable."}), 404
            ext = str(item.get("extension") or "").lower()
            inline = request.args.get("inline") == "1"
            mime = _INLINE_MIMES.get(ext, "application/octet-stream") if inline else "application/octet-stream"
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
        name, extension, stream, size = parsed
        blob_id = uuid.uuid4().hex
        folder = _data_dir() / "workspace_uploads" / case_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (blob_id + extension)
        try:
            from backend.storage.upload_stream import save_upload
            save_upload(stream, path, size)
            updated = workspace_attachment_write(
                actor,
                case_id,
                new_version_id=attachment_id,
                version_meta={
                    "blob_id": blob_id,
                    "name": name,
                    "size": size,
                    "extension": extension,
                    "created_at": _now_iso(),
                    "uploaded_by": actor.get("name", ""),
                    "uploaded_by_id": str(actor["id"]),
                },
            )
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
            if not path.is_file():
                return jsonify({"error": "Version file unavailable."}), 404
            inline = request.args.get("inline") == "1"
            mime = _INLINE_MIMES.get(ext, "application/octet-stream") if inline else "application/octet-stream"
            return send_file(path, as_attachment=not inline, download_name=ver.get("name") or item["name"], mimetype=mime)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.route("/api/workspace/cases/<case_id>/attachments/bulk", methods=["POST"])
    def api_workspace_attachments_bulk(case_id):
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True) or {}
        action = str(data.get("action") or "").strip().lower()
        ids = [str(x).strip() for x in (data.get("ids") or []) if str(x).strip()][:100]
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

    return (
        _ALLOWED_UPLOAD_EXTS,
        _read_validated_upload,
        api_workspace_attachment_upload,
        _INLINE_MIMES,
        api_workspace_attachment_file,
        api_workspace_attachment_new_version,
        api_workspace_attachment_version_file,
        api_workspace_attachments_bulk,
    )
