"""Support tickets, their conversation and its files."""
import hmac
import io
import re
from datetime import datetime, timedelta, timezone

from flask import g, jsonify, request, send_file, session

from api.routes import release_notes, support_private_notes
from backend.storage import db as kurtex_db
from backend.storage.feedback_files import FeedbackFiles, TYPES as FILE_TYPES


MAX_FILE = 10 * 1024 * 1024


def register(app, logger, get_data_dir, _website_role, _current_allowed_pages, ai_configured, _cf_ai, get_bot_token, *, files=None, telegram_file=None):
    files = files or FeedbackFiles(lambda: get_data_dir() / "feedback_uploads")
    if telegram_file is None:
        def telegram_file(file_id):
            import asyncio
            from telegram import Bot
            async def fetch():
                async with Bot(get_bot_token()) as bot:
                    return bytes(await (await bot.get_file(file_id)).download_as_bytearray())
            return asyncio.run(fetch())

    def _drop_file(key):
        if key and hasattr(files, "drop"):
            files.drop(key)

    def _keep_file(raw, mime):
        """(key, denied)"""
        try:
            return files.put(raw, mime), None
        except Exception:
            logger.exception("Unable to store a report attachment")
            return "", (jsonify({"error": "The file couldn't be saved. Try again."}), 503)

    def _read_file(key):
        """(bytes, denied)"""
        if not re.fullmatch(r"[0-9a-f]{40}\.(?:png|jpg|webp|pdf)", key):
            return None, (jsonify({"error": "Attachment not found."}), 404)
        try:
            return files.read(key, MAX_FILE), None
        except FileNotFoundError:
            return None, (jsonify({"error": "Attachment is missing."}), 404)
        except OverflowError:
            return None, (jsonify({"error": "Attachment exceeds display limit."}), 413)
        except Exception:
            logger.exception("Unable to read a report attachment")
            return None, (jsonify({"error": "Attachment is unavailable right now."}), 503)

    def _feedback_actor(write=False):
        from backend.storage.user_store import get_user
        user = session.get("user")
        if not user:
            return None, (jsonify({"error": "unauthorized"}), 401)
        if write:
            token = session.get("workspace_csrf", "")
            if not getattr(g, "mobile_authenticated", False) and (
                not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", ""))
            ):
                return None, (jsonify({"error": "Invalid workspace security token. Reload and try again."}), 403)
        stored = get_user(user["id"])
        if not stored:
            return None, (jsonify({"error": "Access denied."}), 403)
        role = _website_role(stored.get("role"))
        if role == "developer":
            return {**stored, "id": int(user["id"]), "role": role}, None
        if role == "super_admin" and "bot_issues" in _current_allowed_pages():
            return {**stored, "id": int(user["id"]), "role": role}, None
        return None, (jsonify({"error": "Access denied."}), 403)

    def _feedback_thread_access(feedback_id: str):
        """Reporter sees only their tickets; dev/managers see the triage queue."""
        from backend.storage import feedback_store
        from backend.storage.user_store import get_user
        logged_in = session.get("user") or {}
        if not logged_in.get("id"):
            return None, None, (jsonify({"error": "Sign in required."}), 401)
        user = get_user(int(logged_in["id"]))
        if not user:
            return None, None, (jsonify({"error": "Not authorized."}), 403)
        role = _website_role(user.get("role"))
        manager = role == "developer" or (role == "super_admin" and "bot_issues" in _current_allowed_pages())
        item = (feedback_store.get_feedback(feedback_id) if manager
                else feedback_store.get_feedback_by_user(feedback_id, int(logged_in["id"])))
        if not item:
            return None, None, (jsonify({"error": "Report not found."}), 404)
        return item, ("manager" if manager else "reporter"), None

    def _feedback_csrf_error():
        token = session.get("workspace_csrf", "")
        if getattr(g, "mobile_authenticated", False):
            return None
        if not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", "")):
            return jsonify({"error": "Invalid security token. Refresh and retry."}), 403
        return None

    api_dashboard_support_insights, api_dashboard_release_notes = release_notes.register(
        app, logger, get_data_dir, _website_role, _feedback_csrf_error, ai_configured, _cf_ai)
    api_support_private_notes, api_support_private_note_update, api_support_private_note_file = support_private_notes.register(
        app, _feedback_thread_access, _feedback_csrf_error, _keep_file, _read_file, _drop_file)

    @app.route("/api/bot/feedback/<feedback_id>/messages", methods=["GET", "POST"])
    def api_bot_feedback_messages(feedback_id):
        """Browser-only conversations; no Telegram delivery for new messages."""
        from backend.storage import feedback_store
        from backend.storage.user_store import get_user
        item, role, denied = _feedback_thread_access(feedback_id)
        if denied:
            return denied
        if request.method == "GET":
            from backend.storage import my_reports
            return jsonify({"items": feedback_store.list_feedback_messages(feedback_id), "events": my_reports.list_events(feedback_id),
                            "locked": item["status"] == "resolved"})
        csrf = _feedback_csrf_error()
        if csrf:
            return csrf
        if item["status"] == "resolved":
            return jsonify({"error": "Resolved reports are read-only."}), 409

        is_multipart = request.mimetype == "multipart/form-data"
        form = request.form if is_multipart else (request.get_json(silent=True) or {})
        if not isinstance(form, dict) and not is_multipart:
            return jsonify({"error": "Invalid message."}), 400
        # In "My reports" a developer writes as the person who sent the report, not as the team.
        if form.get("as") == "reporter" and int(item["user_id"]) == int((session.get("user") or {}).get("id") or 0):
            role = "reporter"
        message = str(form.get("message") or "").strip()
        uploaded = request.files.get("file")
        if len(message) > 3000 or (not message and not uploaded):
            return jsonify({"error": "Write a message (up to 3000 characters) or attach a file."}), 400

        file_name = mime = kind = file_key = ""
        if uploaded:
            mime = str(uploaded.mimetype or "").lower().split(";")[0]
            if mime not in FILE_TYPES:
                return jsonify({"error": "Only PNG, JPG, WebP and PDF files are supported."}), 415
            binary = uploaded.stream.read(10 * 1024 * 1024 + 1)
            if len(binary) > 10 * 1024 * 1024:
                return jsonify({"error": "Attachment must not exceed 10 MB."}), 413
            valid = (
                binary.startswith(b"\x89PNG\r\n\x1a\n") if mime == "image/png" else
                binary.startswith(b"\xff\xd8\xff") if mime == "image/jpeg" else
                binary.startswith(b"RIFF") and binary[8:12] == b"WEBP" if mime == "image/webp" else
                binary.startswith(b"%PDF-")
            )
            if not valid:
                return jsonify({"error": "Attachment contents do not match its file type."}), 415
            from werkzeug.utils import secure_filename
            file_name = secure_filename(uploaded.filename or "attachment")[:130] or "attachment"
            kind = "photo" if mime.startswith("image/") else "document"
            # Existing Telegram images remain accessible by their old IDs;
            # new dashboard files are private files in our own storage.
            file_key, denied = _keep_file(binary, mime)
            if denied:
                return denied

        actor = session.get("user") or {}
        user = get_user(int(actor.get("id")))
        if not user:
            _drop_file(file_key)
            return jsonify({"error": "Sign in required."}), 401
        sender = str(user.get("name") or user.get("first_name") or user.get("username") or "Agent")
        try:
            saved = feedback_store.add_feedback_message(
                feedback_id, author_id=str(actor["id"]), author_name=sender,
                sender_role=role, message=message, media_type=kind,
                local_file_key=file_key, file_name=file_name, mime_type=mime,
            )
        except (ValueError, LookupError, PermissionError) as exc:
            _drop_file(file_key)
            return jsonify({"error": str(exc)}), 409 if "resolved" in str(exc).lower() else 403
        except Exception:
            _drop_file(file_key)
            raise
        if uploaded and not message and form.get("quiet") == "1":  # more files of the message before
            return jsonify({"ok": True, "item": saved})
        try:
            if role == "manager":
                targets = [item["user_id"]]
            else:
                from backend.storage.user_store import get_all_user_dicts
                targets = [u["id"] for u in get_all_user_dicts()
                           if u.get("role") in ("developer", "super_admin")
                           and int(u.get("id") or 0) != int(actor["id"])]
            feedback_store.notify_feedback_users(
                targets, title="New issue conversation message",
                message=f"{sender} replied to a report.",
                feedback_id=feedback_id, kind="issue_reply",
            )
        except Exception:
            logger.exception("Unable to publish issue conversation notification")
        return jsonify({"ok": True, "item": saved})

    @app.route("/api/bot/feedback/<feedback_id>/media/<int:message_id>", methods=["GET"])
    def api_bot_feedback_media(feedback_id, message_id):
        """Authorization-checked media. New files are local; old Telegram IDs remain supported."""
        from backend.storage import feedback_store
        item, role, denied = _feedback_thread_access(feedback_id)
        if denied:
            return denied
        media = feedback_store.get_feedback_media(feedback_id, message_id)
        if not media:
            return jsonify({"error": "Attachment not found."}), 404

        mime = media["mime_type"] if media["mime_type"] in (
            "image/png", "image/jpeg", "image/webp", "application/pdf") else "application/octet-stream"
        name = str(media["file_name"] or "attachment")
        from werkzeug.utils import secure_filename
        safe_name = secure_filename(name) or "attachment"
        local_key = str(media.get("local_file_key") or "")
        if local_key:
            # A random basename, never a user-supplied file path.
            data, denied = _read_file(local_key)
            if denied:
                return denied
            response = send_file(
                io.BytesIO(data), mimetype=mime, as_attachment=not mime.startswith("image/"),
                download_name=safe_name, conditional=True,
            )
        else:
            if not get_bot_token():
                return jsonify({"error": "Older Telegram attachment unavailable."}), 503
            try:
                data = telegram_file(media["telegram_file_id"])
            except Exception:
                logger.exception("Unable to load legacy Telegram attachment")
                return jsonify({"error": "Older attachment unavailable."}), 502
            if len(data) > MAX_FILE:
                return jsonify({"error": "Attachment exceeds display limit."}), 413
            response = send_file(
                io.BytesIO(data), mimetype=mime,
                as_attachment=not mime.startswith("image/"), download_name=safe_name,
            )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.route("/api/bot/feedback", methods=["GET", "POST"])
    def api_bot_feedback_list():
        """Manager queue GET, authenticated dashboard submission POST."""
        from backend.storage import feedback_store
        from backend.storage.user_store import get_user
        if request.method == "POST":
            csrf = _feedback_csrf_error()
            if csrf:
                return csrf
            actor = session.get("user") or {}
            if not actor.get("id"):
                return jsonify({"error": "Sign in required."}), 401
            user = get_user(int(actor["id"]))
            if not user:
                return jsonify({"error": "Not authorized."}), 403
            payload = request.get_json(silent=True) or {}
            category = str(payload.get("category") or "bug")
            message = str(payload.get("message") or "").strip()
            if category not in feedback_store.VALID_CATEGORIES:
                return jsonify({"error": "Invalid report type."}), 400
            if not 5 <= len(message) <= 3000:
                return jsonify({"error": "Describe the issue in 5–3000 characters."}), 400
            try:
                # Prevent an accidental submit loop from flooding the shared queue.
                with kurtex_db.read_conn(get_data_dir()) as conn:
                    recent = conn.execute(
                        "SELECT COUNT(*) AS n FROM bot_feedback WHERE user_id=? "
                        "AND created_at>=?",
                        (int(actor["id"]), (datetime.now(timezone.utc)-timedelta(minutes=10)).isoformat()),
                    ).fetchone()["n"]
                if int(recent) >= 8:
                    return jsonify({"error": "Too many new reports. Try again shortly."}), 429
            except Exception:
                logger.exception("Unable to check report rate limit")
                return jsonify({"error": "Report submission temporarily unavailable."}), 503
            try:
                item = feedback_store.create_feedback(
                    user_id=int(actor["id"]),
                    user_name=str(user.get("name") or user.get("first_name") or user.get("username") or f"User {actor['id']}"),
                    username=str(user.get("username") or ""),
                    user_role=str(user.get("role") or "agent"),
                    category=category, message=message,
                    diagnostics={key: str(value)[:300] for key, value in (payload.get("diagnostics") or {}).items()
                                 if key in ("page", "chat", "browser", "platform", "screen", "dashboard_version")}
                    if isinstance(payload.get("diagnostics"), dict) else {},
                )
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            try:
                from backend.storage.user_store import get_all_user_dicts
                targets = [u["id"] for u in get_all_user_dicts()
                           if u.get("role") in ("developer", "super_admin")
                           and int(u.get("id") or 0) != int(actor["id"])]
                feedback_store.notify_feedback_users(
                    targets, title="New issue report",
                    message=f"{item['user_name']} reported an issue.",
                    feedback_id=item["id"], kind="issue_created",
                )
            except Exception:
                logger.exception("Unable to notify developers of a new report")
            return jsonify({"ok": True, "item": item}), 201

        actor, error = _feedback_actor(write=False)
        if error:
            return error
        status_filter = (request.args.get("status") or "").strip().lower() or None
        data = feedback_store.list_feedback(status=status_filter)
        from backend.storage.user_store import get_all_user_dicts
        assignees = [{"id": str(u["id"]), "name": str(u.get("name") or u.get("first_name") or u.get("username") or u["id"])}
                     for u in get_all_user_dicts() if _website_role(u.get("role")) == "developer"]
        return jsonify({**data, "can_manage": True, "assignees": assignees})

    @app.route("/api/bot/feedback/<feedback_id>", methods=["PATCH", "POST", "DELETE"])
    def api_bot_feedback_item(feedback_id):
        actor, error = _feedback_actor(write=True)
        if error:
            return error
        from backend.storage import feedback_store

        if request.method == "DELETE":
            try:
                deleted = feedback_store.delete_feedback(feedback_id)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 409
            if not deleted:
                return jsonify({"error": "Report not found."}), 404
            return jsonify({"ok": True, **feedback_store.list_feedback()})

        payload = request.get_json(silent=True) or {}
        status = payload.get("status")
        admin_note = payload.get("admin_note")
        internal_note = payload.get("internal_note")
        resolution_reason = payload.get("resolution_reason")
        assigned_to = payload.get("assigned_to")
        known_title = payload.get("known_title")
        if known_title is not None and not (isinstance(known_title, str) and (not known_title.strip() or 5 <= len(known_title.strip()) <= 120)):
            return jsonify({"error": "Describe the problem in 5 to 120 characters."}), 400
        before = feedback_store.get_feedback(feedback_id)
        if assigned_to is not None:
            from backend.storage.user_store import get_all_user_dicts
            valid = {str(u["id"]) for u in get_all_user_dicts()
                     if u.get("role") in ("developer", "super_admin")}
            if str(assigned_to) and str(assigned_to) not in valid:
                return jsonify({"error": "Choose an active developer to assign this ticket."}), 400
        actor_name = (
            actor.get("first_name")
            or actor.get("name")
            or actor.get("username")
            or f"User {actor.get('id')}"
        )
        try:
            updated = feedback_store.update_feedback(
                feedback_id,
                status=status,
                admin_note=admin_note,
                internal_note=internal_note,
                resolution_reason=resolution_reason,
                assigned_to=assigned_to,
                resolved_by=str(actor_name),
                actor_id=str(actor["id"]),
                known_title=known_title,
            )
        except ValueError as exc:
            msg = str(exc)
            return jsonify({"error": msg}), 409 if "locked" in msg else 400
        if not updated:
            return jsonify({"error": "Report not found."}), 404

        # Dashboard-only reports: never send status updates through the Telegram bot.
        notified = False
        try:
            # Assigning it or listing it as known is not news for the person who sent it.
            if before and before["status"] != updated["status"]:
                feedback_store.notify_feedback_users(
                    [updated["user_id"]], title="Report status updated",
                    message=f"Your report is now {updated['status'].replace('_', ' ')}.",
                    feedback_id=feedback_id, kind="issue_status",
                )
                if updated["status"] == "resolved" and updated["known_title"]:
                    from backend.storage import my_reports
                    feedback_store.notify_feedback_users(
                        my_reports.followers(feedback_id), title="A known problem is solved",
                        message=updated["known_title"], feedback_id="", kind="issue_known",
                    )
        except Exception:
            logger.exception("Unable to publish issue status notification")
        return jsonify({
            "ok": True,
            "item": updated,
            "notified": notified,
            **feedback_store.list_feedback(),
        })

    return (_feedback_actor, _feedback_thread_access, _feedback_csrf_error, api_dashboard_support_insights, api_dashboard_release_notes, api_support_private_notes, api_support_private_note_update, api_support_private_note_file, api_bot_feedback_messages, api_bot_feedback_media, api_bot_feedback_list, api_bot_feedback_item,)
