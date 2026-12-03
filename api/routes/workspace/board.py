"""Live Board board: explicit request and domain dependencies."""
from __future__ import annotations
import hmac
from flask import g
from flask import jsonify
from flask import request
from backend.storage import case_store
from backend.storage import db as kurtex_db
from backend.core.case_snapshot import normalize as normalize_case
from backend.core.app_time import chicago_date_str


def register_board(*,
    app,
    serialize_case,
    load_cases,
    use_default_cases,
    get_all_user_dicts,
    case_delete_permissions,
    is_maintenance_report,
    workspace_revision,
    _data_dir,
    _workspace_can_manage,
    _workspace_can_move,
    _workspace_actor_read,
    _workspace_board_version,
    _BACKEND_BUILD_ID,
):
    @app.route("/api/workspace/board")
    def api_workspace_board():
        """Compact active board with incremental cursor delta sync."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        since = request.args.get("since", "")[:64]
        # Capture both checkpoints before reading rows. A subsequent mutation
        # can then be replayed even when it commits during serialization.
        latest_cursor = kurtex_db.get_latest_event_cursor(_data_dir())
        version = _workspace_board_version(actor)
        cursor_raw = request.args.get("cursor", "").strip()
        req_cursor = int(cursor_raw) if cursor_raw.isascii() and cursor_raw.isdecimal() and len(cursor_raw) <= 19 else None
        if (since and version and hmac.compare_digest(since, version)
                and (req_cursor is None or req_cursor == latest_cursor)):
            return jsonify({"unchanged": True, "version": version, "cursor": latest_cursor, "build_id": _BACKEND_BUILD_ID})

        def _agent_key(value):
            raw = str(value or "").strip()
            return str(int(raw)) if raw.isdecimal() else raw

        def _summarize_board_case(c, roster_by_id):
            summary = serialize_case(c)
            assigned = roster_by_id.get(_agent_key(c.get("agent_id")))
            if assigned:
                name = str(assigned.get("name") or "").strip()
                if name and not name.isdecimal():
                    summary["agent"] = name
                username = str(assigned.get("username") or "").strip().lstrip("@")
                if username and not username.isdecimal():
                    summary["agent_username"] = username
            elif c.get("agent_id") is None or str(c.get("agent_id") or "").strip() == "":
                summary["agent"] = "Unassigned"
            elif str(summary.get("agent") or "").strip().isdecimal():
                summary["agent"] = "Unknown agent"
            summary["reported_at"] = c.get("reported_at") or c.get("opened_at") or ""
            summary["opened_at"] = c.get("opened_at") or ""
            summary["board_rank"] = float(c.get("board_rank") or 0.0)
            summary["revision"] = workspace_revision(c)
            summary["can_manage"] = _workspace_can_manage(c, actor)
            summary["can_reassign"] = _workspace_can_move(c, actor)
            summary["can_comment"] = (not summary.get("is_test")) or (str(actor.get("role") or "").lower() == "developer")
            can_del_board, can_del_perm = case_delete_permissions(c, actor)
            summary["can_delete_board"] = can_del_board
            summary["can_delete_permanent"] = can_del_perm
            active_notes = [
                n
                for n in (c.get("workspace_notes") or [])
                if isinstance(n, dict) and not n.get("deleted_at")
            ]
            human_notes = [
                n
                for n in active_notes
                if str(n.get("author_id") or "").strip() != "system" and not n.get("system")
            ]
            summary["notes_count"] = int(
                bool(c.get("comments") or (c.get("notes") and c.get("notes") != "case reported"))
            ) + len(active_notes)
            summary["note_markers"] = [
                {"at": str(n.get("created_at") or ""), "aid": str(n.get("author_id") or "")}
                for n in human_notes[-20:]
                if n.get("created_at")
            ]
            if human_notes:
                last_aid = str(human_notes[-1].get("author_id") or "")
                last_author_rec = roster_by_id.get(_agent_key(last_aid))
                last_canon_name = str((last_author_rec or {}).get("name") or "").strip()
                summary["last_note_at"] = str(human_notes[-1].get("created_at") or "")
                summary["last_note_author_id"] = last_aid
                summary["last_note_author"] = last_canon_name or str(human_notes[-1].get("author") or "")
            else:
                summary["last_note_at"] = ""
                summary["last_note_author_id"] = ""
                summary["last_note_author"] = ""
            latest = human_notes[-1] if human_notes else {}
            summary["last_note_text"] = str(
                latest.get("text") or ("Attachment" if latest.get("attachments") else "")
                or c.get("comments") or (c.get("notes") if c.get("notes") != "case reported" else "") or ""
            )[:500]
            summary["notes_search"] = " ".join(
                str(n.get("text") or "").strip()
                for n in active_notes
                if n.get("text")
            )[:800]
            summary["files_search"] = " ".join(
                str(f.get("name") or "").strip()
                for f in (c.get("workspace_attachments") or [])
                if isinstance(f, dict) and f.get("name")
            )[:400]
            summary["proofs_count"] = sum(
                1
                for f in (c.get("workspace_attachments") or [])
                if isinstance(f, dict) and str(f.get("category") or "").lower() == "proof"
            )
            return summary

        if req_cursor is not None:
            if 0 < req_cursor <= latest_cursor and use_default_cases():
                events = kurtex_db.get_events_since(req_cursor, limit=85, data_dir=_data_dir())
                if 0 < len(events) <= 80:
                    changed_ids = list(dict.fromkeys(e["case_id"] for e in events if e.get("case_id")))
                    roster_by_id = {
                        _agent_key(u.get("id")): u
                        for u in get_all_user_dicts()
                        if isinstance(u, dict) and u.get("id") is not None
                    }
                    upserted = []
                    removed_ids = []
                    changed_cases = case_store.get_cases_by_ids(changed_ids)
                    for cid in changed_ids:
                        raw_case = changed_cases.get(cid)
                        if not raw_case:
                            removed_ids.append(cid)
                            continue
                        c = normalize_case(raw_case)
                        active_board_item = (
                            is_maintenance_report(c)
                            and not c.get("board_hidden")
                            and c.get("status") == "reported"
                            and not c.get("closed_at")
                            and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12"
                        )
                        if active_board_item:
                            upserted.append(_summarize_board_case(c, roster_by_id))
                        else:
                            removed_ids.append(cid)
                    return jsonify({
                        "unchanged": False,
                        "delta": True,
                        "cursor": events[-1]["cursor"],
                        "version": version,
                        "upserted": upserted,
                        "removed_ids": removed_ids,
                    })

        def _read_board_cases():
            if (
                use_default_cases()
                and case_store._storage_dir().resolve() == _data_dir().resolve()
            ):
                g.case_data_stale = False
                rows = case_store.get_workspace_board_cases("2026-10-12")
                return [normalize_case(c) for c in rows]
            cases = load_cases()
            return [
                c
                for c in cases
                if is_maintenance_report(c)
                and not c.get("board_hidden")
                and c.get("status") == "reported"
                and not c.get("closed_at")
                and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12"
            ]

        board = _read_board_cases()
        board.sort(key=lambda c: c.get("reported_at") or c.get("opened_at") or "", reverse=True)
        roster_by_id = {
            _agent_key(u.get("id")): u
            for u in get_all_user_dicts()
            if isinstance(u, dict) and u.get("id") is not None
        }
        summaries = [_summarize_board_case(c, roster_by_id) for c in board]
        return jsonify({
            "cases": summaries,
            "total": len(board),
            "has_more": False,
            "version": version,
            "cursor": latest_cursor,
            "build_id": _BACKEND_BUILD_ID,
            "unchanged": False,
        })

    return (
        api_workspace_board,
    )
