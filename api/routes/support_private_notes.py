"""Private notes that developers keep next to a support ticket."""
import io

from flask import jsonify, request, send_file, session

from backend.storage.feedback_files import TYPES as FILE_TYPES


def register(app, _feedback_thread_access, _feedback_csrf_error, _keep_file, _read_file, _drop_file):
    @app.route("/api/dashboard/support/<feedback_id>/private-notes", methods=["GET", "POST"])
    def api_support_private_notes(feedback_id):
        """Developer-only notes, persisted separately from the reporter conversation."""
        from backend.storage import feedback_store
        from backend.storage.user_store import get_user
        item, role, denied = _feedback_thread_access(feedback_id)
        if denied:
            return denied
        if role != "manager":
            return jsonify({"error": "Developer permission required."}), 403
        actor = session.get("user") or {}
        if request.method == "GET":
            return jsonify({"items": feedback_store.list_private_notes(feedback_id,str(actor["id"]))})
        csrf = _feedback_csrf_error()
        if csrf:
            return csrf
        body = str((request.form.get("body") if request.mimetype == "multipart/form-data"
                   else (request.get_json(silent=True) or {}).get("body")) or "").strip()
        upload = request.files.get("file")
        file_key = file_name = mime = ""
        if upload:
            from werkzeug.utils import secure_filename
            mime = str(upload.mimetype or "").lower().split(";")[0]
            if mime not in FILE_TYPES:
                return jsonify({"error": "Attach PNG, JPG, WebP or PDF files only."}), 415
            content=upload.stream.read(10*1024*1024+1)
            if len(content)>10*1024*1024:
                return jsonify({"error": "Attachment exceeds 10 MB."}), 413
            valid=(content.startswith(b"\x89PNG\r\n\x1a\n") if mime=="image/png" else
                   content.startswith(b"\xff\xd8\xff") if mime=="image/jpeg" else
                   content.startswith(b"RIFF") and content[8:12]==b"WEBP" if mime=="image/webp" else
                   content.startswith(b"%PDF-"))
            if not valid:
                return jsonify({"error": "File contents do not match the selected type."}), 415
            file_name=secure_filename(upload.filename or "attachment")[:130] or "attachment"
            file_key,denied=_keep_file(content,mime)
            if denied:return denied
        user=get_user(int(actor["id"]))
        author=str(user.get("name") or user.get("first_name") or user.get("username") or actor["id"])
        try:
            saved=feedback_store.create_private_note(feedback_id,author_id=str(actor["id"]),
                author_name=author,body=body,file_key=file_key,file_name=file_name,mime_type=mime)
        except (ValueError,LookupError) as exc:
            _drop_file(file_key)
            return jsonify({"error":str(exc)}),400
        return jsonify({"ok":True,"id":saved["id"],
            "items":feedback_store.list_private_notes(feedback_id,str(actor["id"]))}),201

    @app.route("/api/dashboard/support/<feedback_id>/private-notes/<int:note_id>", methods=["PATCH"])
    def api_support_private_note_update(feedback_id,note_id):
        from backend.storage import feedback_store
        item,role,denied=_feedback_thread_access(feedback_id)
        if denied:return denied
        if role!="manager":return jsonify({"error":"Developer permission required."}),403
        csrf=_feedback_csrf_error()
        if csrf:return csrf
        actor=session.get("user") or {}
        data=request.get_json(silent=True) or {}
        try:
            pinned=data.get("pinned") if isinstance(data.get("pinned"),bool) else None
            vote=int(data["vote"]) if "vote" in data else None
            body=data.get("body") if "body" in data else None
            if body is not None and not isinstance(body,str):
                return jsonify({"error":"Note text must be a string."}),400
            if pinned is None and vote is None and body is None:
                return jsonify({"error":"Choose a note action."}),400
            feedback_store.change_private_note(feedback_id,note_id,user_id=str(actor["id"]),
                                               pinned=pinned,vote=vote,body=body)
        except PermissionError as exc:
            return jsonify({"error":str(exc)}),403
        except (LookupError,ValueError) as exc:
            return jsonify({"error":str(exc)}),400
        return jsonify({"ok":True,"items":feedback_store.list_private_notes(feedback_id,str(actor["id"]))})

    @app.route("/api/dashboard/support/<feedback_id>/private-notes/<int:note_id>/file",methods=["GET"])
    def api_support_private_note_file(feedback_id,note_id):
        from backend.storage import feedback_store
        item,role,denied=_feedback_thread_access(feedback_id)
        if denied:return denied
        if role!="manager":return jsonify({"error":"Developer permission required."}),403
        media=feedback_store.get_private_note_file(feedback_id,note_id)
        if not media:return jsonify({"error":"Attachment not found."}),404
        raw,denied=_read_file(media["file_key"])
        if denied:return denied
        from werkzeug.utils import secure_filename
        return send_file(io.BytesIO(raw),mimetype=media["mime_type"],as_attachment=True,
            download_name=secure_filename(media["file_name"]) or "attachment",conditional=True)

    return api_support_private_notes, api_support_private_note_update, api_support_private_note_file
