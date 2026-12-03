"""cases: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import hashlib
import json
import os
import re
import time
import urllib.parse, urllib.request
from pathlib import Path
from threading import Lock
from backend.ai.maintenance_ai import ranked_cases
from backend.ai.maintenance_ai import tokens
from backend.core.app_time import chicago_date_str
from backend.core.app_time import chicago_now
from backend.core.case_snapshot import DataUnavailable
from backend.core.case_snapshot import normalize as normalize_case
from backend.storage import case_store
from backend.storage import db as kurtex_db
from flask import g
from flask import jsonify
from flask import request
from flask import session
from flask import Response
from flask import send_file


def register_cases(*,
    _workspace_actor,
    _workspace_actor_read,
    _workspace_can_move,
    _workspace_can_manage,
    app,
    logger,
    data_dir,
    path_issue_summary_file,
    use_default_cases,
    valid_date,
    today_str,
    week_start_str,
    fmt_dt,
    case_local_date,
    fmt_secs,
    is_testing,
    is_history_test_case,
    load_cases,
    _request_issue_categories,
    serialize_case,
    _load_role_permissions,
    _website_role,
    _current_allowed_pages,
    _current_viewer_role,
    index,
    _cf_ai,
    _ki_case_id,
    build_kurtex_intelligence,
    _home_case_attention,
    BOT_TOKEN,
):
    _case_intelligence_cache = {"signature": None, "tags": {}}
    _case_intelligence_lock = Lock()


    def _cached_case_intelligence_tags():
        """Compute fleet intelligence once per case version, not per agent/case."""
        try:
            signature = (str(data_dir()), kurtex_db.get_version("cases_version", data_dir()))
        except Exception:
            signature = None
        with _case_intelligence_lock:
            if signature is not None and _case_intelligence_cache["signature"] == signature:
                return _case_intelligence_cache["tags"]
            _, tags = build_kurtex_intelligence([c for c in load_cases() if not is_testing(c)])
            if signature is not None and not getattr(g, "case_data_stale", False):
                _case_intelligence_cache.update(signature=signature, tags=tags)
            return tags


    @app.route("/api/cases")
    def api_cases():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if "cases" not in _current_allowed_pages():
            return jsonify({"error": "You do not have access to Cases."}), 403
        try:
            f = request.args.get("filter","today")
            search = request.args.get("search","").lower().strip()
            date_filter = request.args.get("date","").strip()
            from backend.storage.history_pages import SORTS, case_unit_key, unit_key
            done_unit = unit_key(request.args.get("done_unit"))
            if done_unit and (f != "workspace_closed" or request.args.get("lite") != "1" or len(done_unit) > 128):
                return jsonify({"error": "Invalid closed-case unit filter."}), 400
            if date_filter and not valid_date(date_filter): return jsonify({"error":"Invalid date."}), 400
            try:
                offset = max(0, int(request.args.get("offset", 0)))
            except (TypeError, ValueError):
                offset = 0
            try:
                limit = max(1, min(int(request.args.get("limit", 100)), 500))
            except (TypeError, ValueError):
                limit = 100
            sort = request.args.get("sort", "newest")
            if sort not in SORTS or (sort != "newest" and request.args.get("page_cursor")):
                return jsonify({"error": "Unsupported history sort or cursor."}), 400
            # Indexed Done-lane page: no full-case snapshot or fleet analytics.
            if (f == "workspace_closed" and request.args.get("lite") == "1"
                    and request.args.get("include_test") == "1"
                    and not search and not date_filter
                    and not any(request.args.get(k) for k in ("agent", "source", "status", "exclude_test"))
                    and use_default_cases()
                    and case_store._storage_dir().resolve() == data_dir().resolve()):
                from backend.storage.history_pages import DONE_WHERE, page as history_page
                cursor = request.args.get("page_cursor", "")
                try:
                    unit_matches = (lambda payload: case_unit_key(normalize_case(json.loads(payload))) == done_unit) if done_unit else None
                    result = history_page(data_dir(), where=DONE_WHERE, match=unit_matches, limit=limit, offset=offset,
                                          cursor=cursor, sort=sort, skip_total=request.args.get("skip_total")=="1" and bool(cursor or offset))
                except ValueError:
                    return jsonify({"error":"Invalid history cursor."}), 400
                records = [serialize_case(normalize_case(c)) for c in result.pop("records")]
                return jsonify({**result,"cases":records,"offset":offset,"limit":limit})
            indexed = request.args.get("search_mode") == "indexed"
            if indexed and (not search or request.args.get("lite") != "1" or request.args.get("smart") == "1"):
                return jsonify({"error": "Indexed search requires a nonempty lite query without smart search."}), 400
            # Bounded ordinary history filters; smart search retains its relevance ranking.
            if (f in ("all", "today", "week", "missed", "active", "reassigned", "testing", "__date__", "workspace_closed")
                    and request.args.get("lite") == "1"
                    and (not search or request.args.get("smart") != "1")
                    and use_default_cases()
                    and case_store._storage_dir().resolve() == data_dir().resolve()):
                from backend.storage.history_pages import page as history_page
                where, params = "1=1", ()
                if indexed:
                    from backend.storage.case_fts import available, query_tokens
                    try:
                        tokens = query_tokens(search)
                    except ValueError as exc:
                        return jsonify({"error": str(exc)}), 400
                    if kurtex_db.postgres_enabled():
                        where = "core_search_document(data_json) @@ plainto_tsquery('pg_catalog.simple', ?)"
                        params = (search,)
                    else:
                        with kurtex_db.read_conn(data_dir()) as conn:
                            if not available(conn):
                                return jsonify({"error": "Indexed search has not been enabled."}), 503
                        params = (tokens,)
                        where = "rowid IN (SELECT rowid FROM v2_case_fts WHERE v2_case_fts MATCH ?)"
                needle = "" if indexed else search.casefold()
                agent = request.args.get("agent", "").strip().casefold()[:120]
                source = request.args.get("source", "").strip().lower()
                status = request.args.get("status", "").strip().lower()
                exclude_test = request.args.get("exclude_test") == "1"
                include_test = request.args.get("include_test") == "1"
                day = today_str()
                week = week_start_str()
                searchable = ("unit_number", "issue_text", "driver_name", "report_driver", "group_name",
                              "agent_name", "description", "comments", "notes")

                filters_by_date = bool(date_filter) or f in ("today", "week")
                # The broad history path needs only literal text and fixture flags.
                # Keep the normalized path for rules that rely on legacy field coercion.
                needs_normalization = bool(done_unit or exclude_test or agent or filters_by_date
                                           or status or f not in ("all", "reassigned", "__date__"))

                def matches_literal(case):
                    for field in searchable:
                        value = case.get(field)
                        if value is not None and needle in str(value).casefold():
                            return True
                    return any(
                        needle in str(note.get("text") or "").casefold()
                        for note in case.get("workspace_notes") or [] if isinstance(note, dict)
                    )

                def match(payload):
                    c = json.loads(payload)
                    if needs_normalization or not isinstance(c, dict):
                        c = normalize_case(c)
                    if not needs_normalization and c.get("synthetic_dataset"):
                        # Fixture matching prefers a normalized ID before full_id.
                        c = {**c, "id": "" if c.get("id") is None else str(c["id"])}
                    if done_unit and case_unit_key(c) != done_unit:
                        return 0
                    if f != "testing" and not (include_test and not search and f == "workspace_closed") and is_testing(c):
                        return 0
                    if exclude_test and is_history_test_case(c):
                        return 0
                    if f == "workspace_closed" and not (c.get("status") == "done" and not c.get("board_hidden")
                            and any(isinstance(h, dict) and h.get("action") == "close" for h in (c.get("workspace_history") or []))):
                        return 0
                    if agent and not any(agent in str(c.get(k) or "").casefold() for k in ("agent_name","agent_username")):
                        return 0
                    if source in ("workspace","telegram") and ((str(c.get("source") or "telegram").lower() == "workspace") != (source == "workspace")):
                        return 0
                    if date_filter:
                        if case_local_date(c) != date_filter:
                            return 0
                    elif f == "today" and case_local_date(c) != day:
                        return 0
                    elif f == "week" and case_local_date(c) < week:
                        return 0
                    elif f == "missed" and c.get("status") != "missed":
                        return 0
                    elif f == "active" and c.get("status") not in ("open","assigned","reported"):
                        return 0
                    elif f == "reassigned" and not c.get("reassigned"):
                        return 0
                    elif f == "testing" and not is_testing(c):
                        return 0
                    if status and str(c.get("status") or "").lower() != status:
                        return 0
                    return int(not needle or matches_literal(c))

                cursor = request.args.get("page_cursor", "")
                try:
                    result = history_page(data_dir(), where=where, params=params, limit=limit, offset=offset, cursor=cursor,
                        skip_total=request.args.get("skip_total")=="1" and bool(cursor or offset), match=match, sort=sort)
                except ValueError:
                    return jsonify({"error":"Invalid history cursor."}), 400
                records = [serialize_case(normalize_case(c)) for c in result.pop("records")]
                for record in records:
                    record["ki_tags"] = []
                return jsonify({**result, "cases":records, "offset":offset, "limit":limit})
            if indexed or sort != "newest":
                return jsonify({"error": "Indexed search and sorting require a supported lite history filter."}), 400
            cases = load_cases()
            if f == "workspace":
                if "cases" not in _current_allowed_pages():
                    return jsonify({"error": "You do not have access to cases."}), 403
                from backend.storage.case_store import is_maintenance_report
                # New board starts on Oct 12 Chicago time. Older reports remain in
                # the normal Cases history; editing them must not import them here.
                cases = [c for c in cases if is_maintenance_report(c) and not c.get("board_hidden") and not c.get("closed_at")
                         and c.get("status") == "reported"
                         and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12"]
            include_test = request.args.get("include_test") == "1"
            if f != "testing" and not (include_test and not search and f in ("workspace", "workspace_closed")):
                cases = [c for c in cases if not is_testing(c)]
            if f in {"home_reported", "home_resolved", "home_attention"}:
                if "cases" not in _current_allowed_pages():
                    return jsonify({"error": "You do not have access to cases."}), 403
                from backend.storage.case_store import is_maintenance_report
                now = chicago_now()
                if f == "home_attention":
                    cases = [c for c in cases if _home_case_attention(c, now)]
                elif f == "home_reported":
                    cases = [c for c in cases if is_maintenance_report(c) and
                             chicago_date_str(c.get("reported_at") or c.get("opened_at")) == now.date().isoformat()]
                else:
                    cases = [c for c in cases if str(c.get("status") or "").lower() in {"done", "resolved", "closed"}
                             and chicago_date_str(c.get("closed_at")) == now.date().isoformat()]
            if f == "workspace_closed":
                # A closed case belongs here only when a workspace close action was recorded and not cleared from board.
                cases = [c for c in cases if c.get("status") == "done" and not c.get("board_hidden") and
                         any(isinstance(h, dict) and h.get("action") == "close"
                             for h in (c.get("workspace_history") or []))]
                if done_unit:
                    cases = [c for c in cases if case_unit_key(c) == done_unit]
            agent_filter = request.args.get("agent", "").strip().casefold()[:120]
            if agent_filter:
                cases = [c for c in cases if agent_filter in str(c.get("agent_name") or "").casefold()
                         or agent_filter in str(c.get("agent_username") or "").casefold()]
            source_filter = request.args.get("source", "").strip().lower()
            if source_filter in {"workspace", "telegram"}:
                cases = [c for c in cases if (str(c.get("source") or "telegram").lower() == "workspace") == (source_filter == "workspace")]
            if date_filter:
                cases = [c for c in cases if case_local_date(c) == date_filter]
            elif f == "today":    cases = [c for c in cases if case_local_date(c) == today_str()]
            elif f == "week":     cases = [c for c in cases if case_local_date(c) >= week_start_str()]
            elif f == "missed":   cases = [c for c in cases if c.get("status") == "missed"]
            elif f == "active":   cases = [c for c in cases if c.get("status") in ("open","assigned","reported")]
            elif f == "reassigned": cases = [c for c in cases if c.get("reassigned")]
            elif f == "testing":  cases = [c for c in cases if is_testing(c)]
            status_f = request.args.get("status","").strip().lower()
            if status_f:
                cases = [c for c in cases if (c.get("status") or "").lower() == status_f]
            if search:
                # Search across history; include AI retrieval aliases and fuzzy fault wording
                # only when explicitly requested. The matching is deterministic and never
                # invents cases or relies on external model availability.
                smart = request.args.get("smart") == "1"
                # Workspace global search includes unit IDs, maintenance issues, comments,
                # and historical notes (not just driver/group/description).
                needle = search.casefold()
                searchable = ("unit_number", "issue_text", "driver_name", "report_driver",
                              "group_name", "agent_name", "description", "comments", "notes")
                def literal_match(c):
                    return (any(needle in str(c.get(key) or "").casefold() for key in searchable)
                            or any(needle in str(n.get("text") or "").casefold()
                                   for n in (c.get("workspace_notes") or []) if isinstance(n, dict)))
                exact = [c for c in cases if literal_match(c)]
                if smart and len(search) >= 3:
                    from backend.ai.maintenance_ai import ranked_cases
                    # Existing maintenance-AI subsystem/token matching, used only to
                    # supplement literal hits; preserve all exact hits (no 8-result cap).
                    semantic = ranked_cases(search, cases, limit=min(len(cases), 250))
                    seen = {str(c.get("id")) for c in exact}
                    exact.extend(c for c in semantic if str(c.get("id")) not in seen)
                if smart:
                    exact.sort(key=lambda c: c.get("opened_at") or "", reverse=True)
                    # Literal matches first; AI retrieval matches follow in relevance order.
                    seen_ids = {str(c.get("id")) for c in exact if literal_match(c)}
                    exact = [c for c in exact if str(c.get("id")) in seen_ids] + [c for c in exact if str(c.get("id")) not in seen_ids]
                cases = exact
            if f == "home_attention":
                cases = sorted(cases, key=lambda c: ((_home_case_attention(c, now) or {}).get("attention_rank", 4),
                                                    -((_home_case_attention(c, now) or {}).get("age_hours") or 0)))
            elif not (search and request.args.get("smart") == "1"):
                cases = sorted(cases, key=lambda c: (c.get("reported_at") or c.get("opened_at", "")) if f == "workspace" else c.get("opened_at", ""), reverse=True)
            if request.args.get("exclude_test") == "1":
                cases = [c for c in cases if not is_history_test_case(c)]
            total = len(cases)
            page = cases[offset:offset+limit]
            # The active board does not need historical AI/analytics on every poll.
            if f == "workspace" or request.args.get("lite") == "1" or (search and request.args.get("smart") == "1"):
                ki_tags = {}
            else:
                try:
                    ki_tags=_cached_case_intelligence_tags()
                except Exception:
                    ki_tags={}
            serialized=[]
            for c in page:
                row=serialize_case(c); cid=_ki_case_id(c); row["ki_tags"]=ki_tags.get(cid,[])
                serialized.append(row)
            return jsonify({
                "cases": serialized,
                "total": total, "offset": offset, "limit": limit,
                "has_more": offset + limit < total,
            })
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_cases error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500


    def _case_telegram_media(c):
        """Safe public metadata for legacy Telegram report media (never expose file IDs)."""
        result = []
        for index, entry in enumerate(c.get("media") or []):
            kind, file_id, name = "", "", ""
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                kind, file_id = str(entry[0]), str(entry[1])
            elif isinstance(entry, dict):
                kind = str(entry.get("type") or entry.get("kind") or "")
                file_id = str(entry.get("file_id") or entry.get("id") or "")
                name = str(entry.get("name") or entry.get("file_name") or "")
            if not file_id or kind not in ("photo", "video", "document"):
                continue
            if not name:
                suffix = {"photo": ".jpg", "video": ".mp4", "document": ""}[kind]
                name = "Telegram " + kind + " " + str(index + 1) + suffix
            result.append({"name": name[:160], "type": kind, "index": index,
                           "previewable": bool(BOT_TOKEN)})
        return result

    @app.route("/api/workspace/cases/<case_id>/telegram-media/<int:index>", methods=["DELETE"])
    def api_workspace_telegram_media_delete(case_id, index):
        actor, error = _workspace_actor()
        if error:
            return error
        from backend.storage.case_store import workspace_telegram_media_remove
        try:
            removed = workspace_telegram_media_remove(actor, case_id, index)
            file_id = (str(removed[1]) if isinstance(removed, (tuple, list)) and len(removed) > 1
                       else str(removed.get("file_id") or removed.get("id") or "") if isinstance(removed, dict) else "")
            if file_id:
                cache_key = hashlib.sha256(file_id.encode()).hexdigest()
                cache_dir = data_dir() / "telegram_media_cache"
                (cache_dir / (cache_key + ".bin")).unlink(missing_ok=True)
                (cache_dir / (cache_key + ".json")).unlink(missing_ok=True)
            return jsonify({"ok": True, "message": "Telegram attachment removed from this case."})
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except Exception:
            logger.exception("Unable to remove Telegram attachment reference")
            return jsonify({"error": "Could not remove the attachment. Try again."}), 503

    @app.route("/api/cases/<case_id>/media/<int:index>")
    def api_case_telegram_media(case_id, index):
        """Authenticated, bounded Telegram file proxy for report previews.

        Telegram file IDs and the bot token remain on the server. This is read-only.
        """
        actor, error = _workspace_actor_read()
        if error:
            return error
        if not BOT_TOKEN:
            return jsonify({"error": "Telegram media service is not configured."}), 503
        try:
            case = next((c for c in load_cases() if c.get("id") == case_id), None)
            if not case:
                return jsonify({"error": "Case not found."}), 404
            media = case.get("media") or []
            if index < 0 or index >= len(media):
                return jsonify({"error": "Attachment not found."}), 404
            entry = media[index]
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                kind, file_id = str(entry[0]), str(entry[1])
            elif isinstance(entry, dict):
                kind = str(entry.get("type") or entry.get("kind") or "")
                file_id = str(entry.get("file_id") or entry.get("id") or "")
            else:
                return jsonify({"error": "Attachment unavailable."}), 404
            if kind not in ("photo", "video", "document") or not file_id or len(file_id) > 512:
                return jsonify({"error": "Attachment unavailable."}), 404
            # Cache successful downloads on the existing persistent volume. This avoids
            # expired Telegram download URLs and repeated requests for the same file.
            cache_key = hashlib.sha256(file_id.encode()).hexdigest()
            cache_dir = data_dir() / "telegram_media_cache"
            cache_path = cache_dir / (cache_key + ".bin")
            meta_path = cache_dir / (cache_key + ".json")
            if cache_path.is_file() and meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if cache_path.stat().st_size <= 20 * 1024 * 1024:
                        return send_file(cache_path, mimetype=meta.get("mime", "application/octet-stream"),
                                         as_attachment=False, download_name=meta.get("filename", "attachment"),
                                         max_age=300)
                except (OSError, ValueError):
                    logger.warning("Cached Telegram file is damaged; retrying upstream")
            import urllib.error
            from time import sleep
            info_url = "https://api.telegram.org/bot" + BOT_TOKEN + "/getFile?" + urllib.parse.urlencode({"file_id": file_id})
            info = None
            for attempt in range(2):
                try:
                    with urllib.request.urlopen(info_url, timeout=15) as resp:
                        info = json.loads(resp.read(32768))
                    break
                except urllib.error.HTTPError as exc:
                    # Telegram responds HTTP 400 for videos above the public Bot API
                    # download limit, before returning file_size / file_path.
                    message = ""
                    try:
                        detail = json.loads(exc.read(8192))
                        message = str(detail.get("description", "")).lower()
                    except (ValueError, OSError):
                        pass
                    if "too big" in message or "too large" in message or "file is too" in message:
                        return jsonify({"error": "This Telegram video exceeds the 20 MB Bot API download limit. Re-upload the original video directly to this case (up to 50 MB for videos), or compress it first.", "code": "telegram_file_too_large"}), 413
                    if exc.code in (429, 500, 502, 503, 504) and attempt == 0:
                        sleep(0.4)
                        continue
                    if exc.code in (400, 404):
                        return jsonify({"error": "Telegram no longer provides this file to the bot. Ask the sender to re-upload the original to the case.", "code": "telegram_file_unavailable"}), 404
                    logger.warning("Telegram getFile failed with HTTP %s", exc.code)
                    return jsonify({"error": "Telegram is temporarily unable to provide this file. Retry shortly.", "code": "telegram_upstream"}), 502
                except (TimeoutError, urllib.error.URLError) as exc:
                    if attempt == 0:
                        sleep(0.4)
                        continue
                    logger.warning("Telegram getFile network failure: %s", type(exc).__name__)
                    return jsonify({"error": "Telegram connection timed out. Please retry.", "code": "telegram_timeout"}), 504
            if not info or not info.get("ok") or not isinstance(info.get("result"), dict):
                return jsonify({"error": "Telegram file reference is unavailable. Ask the sender to re-upload the original.", "code": "telegram_file_unavailable"}), 404
            result = info["result"]
            if int(result.get("file_size") or 0) > 20 * 1024 * 1024:
                return jsonify({"error": "This Telegram video exceeds the 20 MB Bot API download limit. Re-upload the original directly to the case (up to 50 MB for videos), or compress it first.", "code": "telegram_file_too_large"}), 413
            file_path = str(result.get("file_path") or "")
            if not file_path or file_path.startswith("/") or ".." in file_path.split("/") or "://" in file_path:
                return jsonify({"error": "Telegram returned an invalid file path.", "code": "telegram_invalid_path"}), 502
            safe_path = "/".join(urllib.parse.quote(segment, safe="") for segment in file_path.split("/"))
            download_url = "https://api.telegram.org/file/bot" + BOT_TOKEN + "/" + safe_path
            content = None
            for attempt in range(2):
                try:
                    with urllib.request.urlopen(download_url, timeout=40) as resp:
                        content = resp.read(20 * 1024 * 1024 + 1)
                    break
                except (urllib.error.URLError, TimeoutError) as exc:
                    if attempt == 0:
                        sleep(0.4)
                        continue
                    logger.warning("Telegram file download failed: %s", type(exc).__name__)
                    return jsonify({"error": "Telegram video download timed out. Retry or upload the original to the case.", "code": "telegram_timeout"}), 504
            if content is None:
                return jsonify({"error": "Telegram video could not be downloaded. Please retry.", "code": "telegram_upstream"}), 502
            if len(content) > 20 * 1024 * 1024:
                return jsonify({"error": "This Telegram file exceeds the 20 MB Bot API download limit. Re-upload the original directly to the case.", "code": "telegram_file_too_large"}), 413
            extension = Path(file_path).suffix.lower()
            mime = {".jpg":"image/jpeg", ".jpeg":"image/jpeg", ".png":"image/png",
                    ".webp":"image/webp", ".gif":"image/gif", ".pdf":"application/pdf",
                    ".mp4":"video/mp4", ".mov":"video/quicktime", ".webm":"video/webm", ".txt":"text/plain"}.get(extension)
            if not mime:
                mime = {"photo":"image/jpeg", "video":"video/mp4"}.get(kind, "application/octet-stream")
            filename = Path(file_path).name.replace('"', '')[:160] or (kind + extension)
            # Cache best-effort. A missing or read-only volume must not break previews.
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                temp_path = cache_dir / (cache_key + ".tmp")
                temp_path.write_bytes(content)
                os.replace(temp_path, cache_path)
                meta_path.write_text(json.dumps({"mime": mime, "filename": filename}), encoding="utf-8")
            except OSError:
                logger.warning("Unable to cache Telegram attachment on persistent volume")
            disposition = "inline" if mime.startswith(("image/", "video/")) or mime == "application/pdf" else "attachment"
            return Response(content, mimetype=mime, headers={
                "Content-Disposition": disposition + '; filename="' + filename + '"',
                "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})
        except Exception:
            logger.exception("Telegram report media preview failed")
            return jsonify({"error": "Unable to retrieve this Telegram attachment. Retry or re-upload the original to the case.", "code": "telegram_upstream"}), 502

    _ISSUE_SUMMARY_CACHE = {}
    _ISSUE_SUMMARY_LOCK = Lock()
    _ISSUE_SUMMARY_MAX_WORDS = 5


    def _issue_summary_fallback(text, limit=_ISSUE_SUMMARY_MAX_WORDS):
        words = re.sub(r"\s+", " ", str(text or "")).strip().split(" ")
        words = [w for w in words if w]
        if len(words) <= limit:
            return " ".join(words)
        return " ".join(words[:limit]).rstrip(",.;:-") + "вЂ¦"


    def _issue_summary_clean(raw, limit=_ISSUE_SUMMARY_MAX_WORDS):
        line = next((ln for ln in str(raw or "").splitlines() if ln.strip()), "")
        line = re.sub(r"^(?:summary|issue|title)\s*[:\-]\s*", "", line.strip(), flags=re.I).strip(" \t\"'`*.")
        words = [w for w in re.split(r"\s+", line) if w]
        return " ".join(words[:limit])


    def _issue_summary_load():
        with _ISSUE_SUMMARY_LOCK:
            if _ISSUE_SUMMARY_CACHE.get("__loaded__"):
                return
            _ISSUE_SUMMARY_CACHE["__loaded__"] = True
            try:
                data = json.loads(path_issue_summary_file().read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    _ISSUE_SUMMARY_CACHE.update({str(k): str(v) for k, v in data.items() if str(v).strip()})
            except Exception:
                pass


    def _issue_summary_for(text):
        """Return a 2-5 word AI headline for a long issue text (cached); short text is returned unchanged."""
        import hashlib
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        if not text:
            return "", False
        if len(text.split(" ")) <= _ISSUE_SUMMARY_MAX_WORDS:
            return text, False
        key = hashlib.sha1(text.lower().encode("utf-8")).hexdigest()
        _issue_summary_load()
        cached = _ISSUE_SUMMARY_CACHE.get(key)
        if cached:
            return cached, True
        try:
            answer = _cf_ai([
                {"role": "system", "content": "You write ultra-short headlines for fleet maintenance reports. Summarize the reported issue in 2 to 5 words as a plain noun phrase, in the same language as the report. Use no quotes, no punctuation at the end, no preamble. Output only the headline."},
                {"role": "user", "content": text[:900]},
            ], max_tokens=24, temperature=0.1)
            summary = _issue_summary_clean(answer)
        except Exception as exc:
            logger.warning("Issue summary failed: %s", exc)
            summary = ""
        if len(summary) < 3:
            return _issue_summary_fallback(text), False
        with _ISSUE_SUMMARY_LOCK:
            _ISSUE_SUMMARY_CACHE[key] = summary
            try:
                store = {k: v for k, v in _ISSUE_SUMMARY_CACHE.items() if k != "__loaded__"}
                if len(store) > 5000:
                    for k in list(store)[:len(store) - 5000]:
                        store.pop(k, None)
                        _ISSUE_SUMMARY_CACHE.pop(k, None)
                tmp = path_issue_summary_file().with_suffix(".tmp")
                tmp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
                tmp.replace(path_issue_summary_file())
            except Exception:
                pass
        return summary, True


    @app.route("/api/case-summary")
    def api_case_summary():
        if not session.get("user"): return jsonify({"error": "unauthorized"}), 401
        case_id = request.args.get("id", "").strip()
        if not case_id: return jsonify({"error": "no id"}), 400
        try:
            if use_default_cases() and case_store._storage_dir().resolve() == data_dir().resolve():
                raw_case, ambiguous = case_store.get_case_or_prefix(case_id)
                if ambiguous: return jsonify({"error": "Ambiguous case ID. Use the full ID."}), 409
                case = normalize_case(raw_case) if raw_case else None
            else:
                cases = load_cases()
                found = [c for c in cases if c["id"] == case_id] or [c for c in cases if c["id"].startswith(case_id)]
                if len(found) > 1: return jsonify({"error": "Ambiguous case ID. Use the full ID."}), 409
                case = found[0] if found else None
            if not case: return jsonify({"error": "not found"}), 404
            text = case.get("issue_text") or case.get("description") or ""
            summary, ai = _issue_summary_for(text)
            return jsonify({"summary": summary, "ai": ai})
        except Exception as exc:
            logger.warning("api_case_summary error: %s", exc)
            return jsonify({"error": "summary unavailable"}), 500



    def _normalize_case_notes(notes):
        if not notes:
            return []
        from backend.storage.user_store import get_all_user_dicts
        users_by_id = {}
        users_by_username = {}
        name_buckets = {}
        for u in get_all_user_dicts():
            if not isinstance(u, dict) or u.get("id") is None:
                continue
            uid = str(u["id"]).strip()
            users_by_id[uid] = u
            uname = str(u.get("username") or "").strip().lstrip("@").lower()
            if uname:
                users_by_username[uname] = u
            dname = str(u.get("name") or "").strip().lower()
            if dname:
                name_buckets.setdefault(dname, []).append(u)
        users_by_name = {k: v[0] for k, v in name_buckets.items() if len(v) == 1}
        normalized = []
        for raw in (notes or []):
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            aid = str(item.get("author_id") or "").strip()
            raw_author = str(item.get("author") or "").strip()
            low_author = raw_author.lower()
            low_handle = low_author.lstrip("@")
            if aid == "system" or item.get("system") or str(item.get("author_role") or "").lower() == "system":
                item["author_role"] = "system"
                if not raw_author:
                    item["author"] = "System"
            else:
                matched_user = None
                if aid and aid in users_by_id:
                    matched_user = users_by_id[aid]
                elif low_handle and low_handle in users_by_username:
                    matched_user = users_by_username[low_handle]
                elif low_author and low_author in users_by_name:
                    matched_user = users_by_name[low_author]
                if matched_user:
                    canon_name = str(matched_user.get("name") or "").strip()
                    if canon_name:
                        item["author"] = canon_name
                    canon_handle = str(matched_user.get("username") or "").strip().lstrip("@")
                    if canon_handle:
                        item["author_username"] = canon_handle
                    if not aid and matched_user.get("id") is not None:
                        item["author_id"] = str(matched_user["id"])
                    item["author_role"] = _website_role(matched_user.get("role"))
                elif item.get("author_role"):
                    item["author_role"] = _website_role(item.get("author_role"))
            normalized.append(item)
        return normalized


    @app.route("/api/case")
    def api_case_detail():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        case_id = request.args.get("id","").strip()
        if not case_id: return jsonify({"error":"no id"}), 400
        try:
            if use_default_cases() and case_store._storage_dir().resolve() == data_dir().resolve():
                raw_case, ambiguous = case_store.get_case_or_prefix(case_id)
                if ambiguous:
                    return jsonify({"error":"Ambiguous case ID. Use the full ID."}), 409
                g.case_data_stale = False
                matches = [normalize_case(raw_case)] if raw_case else []
            else:
                cases = load_cases()
                matches = [c for c in cases if c["id"] == case_id]
                if not matches: matches = [c for c in cases if c["id"].startswith(case_id)]
                if len(matches) > 1: return jsonify({"error":"Ambiguous case ID. Use the full ID."}), 409
            for c in matches:
                if c:
                    role = _current_viewer_role(session["user"])
                    section = request.args.get("section", "")
                    if section:
                        if "cases" not in _load_role_permissions().get(role, []):
                            return jsonify({"error": "Access denied."}), 403
                        from backend.storage.case_sections import section_page
                        from backend.storage.case_store import workspace_revision
                        revision = workspace_revision(c)
                        expected = request.args.get("revision", "")
                        if expected and expected != revision:
                            return jsonify({"error": "Case changed. Reload the section.", "revision": revision}), 409
                        if section == "history" and role not in ("developer", "super_admin"):
                            return jsonify({"error": "Access denied."}), 403
                        sources = {
                            "notes": lambda: _normalize_case_notes(c.get("workspace_notes") or []),
                            "attachments": lambda: c.get("workspace_attachments") or [],
                            "history": lambda: c.get("workspace_history") or [],
                            "telegram_media": lambda: _case_telegram_media(c),
                        }
                        if section not in sources:
                            return jsonify({"error": "Unknown case section."}), 400
                        try:
                            result = section_page(sources[section](), request.args.get("offset", "0"), request.args.get("limit", "50"))
                        except ValueError:
                            return jsonify({"error": "Invalid section pagination."}), 400
                        return jsonify({**result, "case_id": c["id"], "section": section, "revision": revision})
                    data = serialize_case(c)
                    data["ki_tags"] = []
                    # Live Board detail does not consume fleet-wide intelligence tags.
                    # Avoid rebuilding the entire analytics dataset on concurrent writes.
                    if request.args.get("lite") != "1":
                        try:
                            ki_tags = _cached_case_intelligence_tags()
                            data["ki_tags"] = ki_tags.get(_ki_case_id(c), [])
                        except Exception:
                            pass
                    data.update({
                        "full_description": c.get("description",""),
                        "full_notes":       c.get("notes","") or "",
                        "agent_username":   c.get("agent_username",""),
                        "assigned_at":      fmt_dt(c.get("assigned_at")),
                        "resolution_secs":  fmt_secs(c.get("resolution_secs")),
                        "closed_by_name":   c.get("closed_by_name") or "",
                        "reopened_at":      fmt_dt(c.get("reopened_at")),
                        "reopened_by_name": c.get("reopened_by_name") or "",
                        "vehicle_type":     c.get("vehicle_type",""),
                        "unit_number":      c.get("unit_number",""),
                        "report_driver":    c.get("report_driver",""),
                        "issue_text":       c.get("issue_text",""),
                        "load_type":        c.get("load_type", "") or (c.get("report_data") or {}).get("load", ""),
                        "issue_category":   data.get("issue_category", ""),
                        "issue_category_source": data.get("issue_category_source", ""),
                        "issue_categories": _request_issue_categories(),
                        "board_stage":      c.get("board_stage", ""),
                        "shop_info":        c.get("shop_info", ""),
                        "amount":           c.get("amount", ""),
                        "agent_id":         c.get("agent_id"),
                        "can_reassign":     _workspace_can_move(c, session["user"]),
                        "priority":         c.get("priority",""),
                        "pickup":           c.get("pickup",""),
                        "delivery":         c.get("delivery",""),
                        "part_number":      c.get("part_number", "") or (c.get("report_data") or {}).get("part_number", ""),
                        "comments":         c.get("comments",""),
                        "location":         c.get("location",""),
                        "setpoint":         c.get("setpoint",""),
                        "current_temp":     c.get("current_temp",""),
                        "temp_recorder":    c.get("temp_recorder",""),
                        "attachments": _case_telegram_media(c),
                        "updated": fmt_dt(c.get("updated_at") or c.get("closed_at") or c.get("reported_at") or c.get("assigned_at") or c.get("opened_at")),
                        "card_color": c.get("card_color") or "",
                        "workspace_notes": _normalize_case_notes(c.get("workspace_notes") or []),
                        "workspace_attachments": c.get("workspace_attachments") or [],
                        "workspace_history": (c.get("workspace_history") or []) if role in ("developer", "super_admin") else [],
                        "can_view_history": role in ("developer", "super_admin"),
                        "is_test": bool(c.get("is_test") or c.get("is_testing")),
                        "test_marked_by_name": c.get("test_marked_by_name") or "",
                        "test_marked_at": fmt_dt(c.get("test_marked_at")),
                        "can_toggle_test": role == "developer",
                        "can_manage": _workspace_can_manage(c, session["user"]),
                        "can_comment": (not bool(c.get("is_test") or c.get("is_testing"))) or (role == "developer"),
                        "can_pin": _workspace_can_manage(c, session["user"]),
                        "can_moderate": (role in ("developer", "super_admin")) and ((not bool(c.get("is_test") or c.get("is_testing"))) or (role == "developer")),
                        "viewer_role": role,
                        "viewer_id": str(session["user"]["id"]),
                    })
                    from backend.storage.case_store import case_delete_permissions, workspace_revision
                    has_cases_perm = "cases" in _load_role_permissions().get(data["viewer_role"], [])
                    can_del_board, can_del_perm = case_delete_permissions(c, data["viewer_role"], has_cases_access=has_cases_perm)
                    data["can_delete_board"] = can_del_board
                    data["can_delete_permanent"] = can_del_perm
                    data["revision"] = workspace_revision(c)
                    return jsonify(data)
            return jsonify({"error":"not found"}), 404
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_case error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500

    return (
        _case_intelligence_cache,
        _case_intelligence_lock,
        _cached_case_intelligence_tags,
        api_cases,
        _case_telegram_media,
        api_workspace_telegram_media_delete,
        api_case_telegram_media,
        _ISSUE_SUMMARY_CACHE,
        _ISSUE_SUMMARY_LOCK,
        _ISSUE_SUMMARY_MAX_WORDS,
        _issue_summary_fallback,
        _issue_summary_clean,
        _issue_summary_load,
        _issue_summary_for,
        api_case_summary,
        _normalize_case_notes,
        api_case_detail,
    )
