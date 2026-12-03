"""Live Board history: explicit request and domain dependencies."""
from __future__ import annotations
import csv
import io
import urllib.parse
from flask import Response
from flask import g
from flask import jsonify
from flask import request
from flask import stream_with_context
from backend.storage import case_store
from backend.core.case_snapshot import normalize as normalize_case
from backend.core.app_time import chicago_now


def register_history(*,
    app,
    logger,
    _website_role,
    serialize_case,
    csv_cell,
    load_cases,
    is_testing,
    use_default_cases,
    get_all_user_dicts,
    read_lane_labels,
    snapshot,
    is_maintenance_report,
    get_workspace_board_prefs,
    _data_dir,
    _can_view_live_activity,
    _workspace_actor_read,
):
    @app.route("/api/workspace/done-export")
    def api_workspace_done_export():
        actor, error = _workspace_actor_read()
        if error:
            return error
        if not _can_view_live_activity(actor):
            return jsonify(error="Only managers can export the Done lane."), 403

        from backend.storage.history_pages import iter_done

        data_dir = _data_dir()
        watched = set(get_workspace_board_prefs(actor["id"], data_dir).get("watchlist_ids", []))
        lane_labels = read_lane_labels(data_dir)
        filename = f"kurtex-live-board-done-{chicago_now().date().isoformat()}.csv"

        def rows():
            buffer = io.StringIO()
            writer = csv.writer(buffer)

            def encode(values):
                buffer.seek(0)
                buffer.truncate()
                writer.writerow(csv_cell(str(value if value is not None else "")) for value in values)
                return buffer.getvalue()

            yield "\ufeff" + encode([
                "Case Code", "Unit #", "Equipment", "Driver", "Priority", "IMPORTANT",
                "Assigned Agent", "Workflow Stage", "Issue Category", "Reported Issue",
                "Shop / Vendor", "Amount ($)", "Comments", "Updated At", "Reported At",
            ])
            for raw in iter_done(data_dir):
                case = normalize_case(raw)
                summary = serialize_case(case)
                stage = summary["board_stage"]
                yield encode([
                    summary["id"], summary["unit_number"], (summary["vehicle_type"] or "truck").upper(),
                    summary["report_driver"], summary["priority"], "Pinned" if summary["full_id"] in watched else "",
                    summary["agent"], lane_labels.get("stage:" + stage) or stage or "Assigned Agent",
                    summary["issue_category"], summary["issue_text"], summary["shop_info"],
                    summary["amount"], summary["notes_count"], case.get("updated_at"),
                    case.get("reported_at") or case.get("opened_at"),
                ])

        return Response(stream_with_context(rows()), content_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Accel-Buffering": "no",
        })


    @app.route("/api/workspace/repair-spend", methods=["GET"])
    def api_workspace_repair_spend():
        actor, error = _workspace_actor_read()
        if error:
            return error
        # Use the same management role policy as global workspace history.
        if not _can_view_live_activity(actor):
            return jsonify({"error": "Repair spending is restricted to managers and developers."}), 403
        from backend.core.repair_spend import build_repair_spend, period_bounds
        try:
            period = request.args.get("period", "month")
            anchor = request.args.get("date", "")
            equipment = request.args.get("equipment", "all")
            if equipment not in ("all", "truck", "trailer", "reefer"):
                raise ValueError("Invalid equipment filter.")
            start, end = period_bounds(period, anchor)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        dataset = request.args.get("dataset", "real")
        if dataset not in ("real", "simulation"):
            return jsonify({"error": "Invalid data source."}), 400
        if dataset == "simulation" and str(actor.get("role") or "").lower() != "developer":
            return jsonify({"error": "Simulation analytics are developer-only."}), 403
        from backend.core.repair_spend_cache import cached_report
        if (use_default_cases()
                and case_store._storage_dir().resolve() == _data_dir().resolve()):
            try:
                result = cached_report(_data_dir(), start, end, period, equipment, dataset)
                return jsonify({**result, "stale": False})
            except Exception:
                logger.warning("Streaming repair analytics unavailable; using existing snapshot")
        cases = load_cases()
        result = build_repair_spend(cases, start, end, period, equipment, dataset)
        result["stale"] = bool(getattr(g, "case_data_stale", False))
        return jsonify(result)

    @app.route("/api/workspace/proofs", methods=["GET"])
    def api_workspace_proofs():
        actor, error = _workspace_actor_read()
        if error:
            return error
        is_dev = str(actor.get("role") or "").lower() == "developer"
        is_mgr_or_dev = actor.get("role") in ("developer", "super_admin")
        proof_filter = str(request.args.get("proof_type") or "").strip().lower()
        q = str(request.args.get("q") or "").strip().lower()
        items = []
        for raw_c in load_cases():
            if not is_maintenance_report(raw_c):
                continue
            is_test = bool(raw_c.get("is_test") or raw_c.get("is_testing"))
            if not is_dev and is_test:
                continue
            cid = str(raw_c.get("id") or "")
            unit = str(raw_c.get("unit_number") or "").strip()
            driver = str(raw_c.get("report_driver") or raw_c.get("driver_name") or "").strip()
            status = str(raw_c.get("status") or "reported")
            is_assigned_actor = bool(actor.get("id") is not None and str(raw_c.get("agent_id") or "") == str(actor["id"]))
            for a in (raw_c.get("workspace_attachments") or []):
                if not isinstance(a, dict) or not a.get("id"):
                    continue
                if str(a.get("category") or "").lower() != "proof":
                    continue
                pt = str(a.get("proof_type") or "repair_proof").lower()
                if proof_filter and proof_filter != "all" and pt != proof_filter:
                    continue
                hay = " ".join([
                    str(a.get("name") or ""),
                    str(a.get("description") or ""),
                    unit,
                    driver,
                    str(a.get("uploaded_by") or ""),
                ]).lower()
                if q and q not in hay:
                    continue
                is_uploader = bool(actor.get("id") is not None and str(a.get("uploaded_by_id") or "") == str(actor["id"]))
                can_edit = (not is_test or is_dev) and (is_mgr_or_dev or is_uploader or is_assigned_actor)
                items.append({
                    "id": a["id"],
                    "case_id": cid,
                    "unit_number": unit,
                    "driver": driver,
                    "case_status": status,
                    "name": a.get("name") or "Proof",
                    "extension": a.get("extension") or "",
                    "size": int(a.get("size") or 0),
                    "category": "proof",
                    "proof_type": pt,
                    "description": a.get("description") or "",
                    "version_num": int(a.get("version_num") or len(a.get("versions") or []) or 1),
                    "versions": a.get("versions") if isinstance(a.get("versions"), list) else [],
                    "uploaded_by": a.get("uploaded_by") or "Agent",
                    "uploaded_by_id": str(a.get("uploaded_by_id") or ""),
                    "can_edit": can_edit,
                    "created_at": a.get("created_at") or "",
                    "url": f"/api/workspace/cases/{urllib.parse.quote(cid, safe='')}/attachments/{urllib.parse.quote(str(a['id']), safe='')}",
                })
        items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return jsonify({"ok": True, "proofs": items[:150], "total": len(items)})

    @app.route("/api/workspace/history", methods=["GET"])
    def api_workspace_history():
        """Return global audit history for Managers & Developers with filters."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        role = str(actor.get("role") or "").lower()
        if role not in ("developer", "super_admin"):
            return jsonify({"error": "Only managers and developers can view global activity history."}), 403
        actor_filter = str(request.args.get("actor") or "all").strip()
        action_filter = str(request.args.get("action") or "all").strip().lower()
        days_raw = str(request.args.get("days") or "30").strip().lower()
        days: int | None
        if days_raw in ("all", "0", "none", ""):
            days = None
        else:
            try:
                days = max(1, min(int(days_raw), 3650))
            except (TypeError, ValueError):
                days = 30
        q = str(request.args.get("q") or "").strip()
        try:
            limit = max(1, min(int(request.args.get("limit") or 80), 250))
        except (TypeError, ValueError):
            limit = 80
        try:
            offset = max(0, int(request.args.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0

        data = case_store.get_global_workspace_history(
            actor_filter=actor_filter,
            action_filter=action_filter,
            days=days,
            query=q,
            include_test=(role == "developer"),
            limit=limit,
            offset=offset,
        )
        # Merge active team roster canonically by user ID (only merge ID-less legacy names when display name is unique)
        synthetic_low = {"", "system", "team member", "deleted record (legacy)", "unknown"}
        all_roster = [u for u in get_all_user_dicts() if isinstance(u, dict) and u.get("id") is not None]
        real_ids = {str(u["id"]) for u in all_roster}
        user_name_counts: dict[str, int] = {}
        for u in all_roster:
            un = str(u.get("name") or "").strip().lower()
            if un and un not in synthetic_low:
                user_name_counts[un] = user_name_counts.get(un, 0) + 1
        roster_actors = {}
        unowned_name_to_key = {}
        for a in data.get("actors", []):
            uname = str(a.get("name") or "").strip()
            if uname.lower() in synthetic_low:
                continue
            aid = str(a.get("id") or "").strip()
            k = aid if (aid and aid in real_ids) else f"name:{uname.lower()}"
            if k in roster_actors:
                roster_actors[k]["count"] = int(roster_actors[k].get("count") or 0) + int(a.get("count") or 0)
            else:
                roster_actors[k] = {**a, "key": aid if (aid and aid in real_ids) else k}
            if k.startswith("name:") and user_name_counts.get(uname.lower(), 0) == 1:
                unowned_name_to_key[uname.lower()] = k
        for u in all_roster:
            uid = str(u.get("id") or "")
            uname = str(u.get("name") or "").strip()
            uhandle = str(u.get("username") or "").strip().lstrip("@")
            urole = _website_role(u.get("role"))
            if not uid or not uname or uname.lower() in synthetic_low:
                continue
            if uid in roster_actors:
                roster_actors[uid]["role"] = urole or roster_actors[uid].get("role") or ""
                if uhandle and not roster_actors[uid].get("username"):
                    roster_actors[uid]["username"] = uhandle
                continue
            existing_key = unowned_name_to_key.pop(uname.lower(), "") if user_name_counts.get(uname.lower(), 0) == 1 else ""
            if existing_key and existing_key in roster_actors:
                existing = roster_actors.pop(existing_key)
                existing["id"] = uid
                existing["key"] = uid
                existing["role"] = urole or existing.get("role") or ""
                if uhandle:
                    existing["username"] = uhandle
                roster_actors[uid] = existing
            else:
                roster_actors[uid] = {"key": uid, "id": uid, "name": uname, "username": uhandle, "role": urole, "count": 0}
        merged_actors = sorted(roster_actors.values(), key=lambda a: (-int(a.get("count") or 0), str(a.get("name") or "").lower()))
        return jsonify({
            "ok": True,
            "events": data["events"],
            "total": data["total"],
            "has_more": data["has_more"],
            "summary": data["summary"],
            "actors": merged_actors,
        })

    @app.route("/api/workspace/agents/<agent_id>/recent-actions", methods=["GET"])
    def api_workspace_agent_recent_actions(agent_id):
        """Return up to 5 latest workspace actions for an agent (managers & developers only)."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        if not _can_view_live_activity(actor):
            return jsonify({"error": "Only managers and developers can view teammate activity history."}), 403
        role = str(actor.get("role") or "").lower()
        target_id = str(agent_id or "").strip()
        if not target_id:
            return jsonify({"ok": True, "agent_id": "", "events": []})
        try:
            limit = max(1, min(int(request.args.get("limit") or 5), 10))
        except (TypeError, ValueError):
            limit = 5
        data = case_store.get_global_workspace_history(
            actor_filter=target_id,
            action_filter="all",
            days=30,
            query="",
            include_test=(role == "developer"),
            limit=limit,
            offset=0,
        )
        events = list(data.get("events") or [])[:limit]
        if role not in ("developer", "super_admin"):
            for ev in events:
                if isinstance(ev, dict):
                    ev.pop("deleted_snapshot", None)
        return jsonify({"ok": True, "agent_id": target_id, "events": events})

    return (
        api_workspace_done_export,
        api_workspace_repair_spend,
        api_workspace_proofs,
        api_workspace_history,
        api_workspace_agent_recent_actions,
    )
