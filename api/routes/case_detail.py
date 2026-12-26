"""Case details and expense resolution; existing serializers and access helpers are injected."""
from flask import g, jsonify, request, session
from time import perf_counter
from backend.storage import case_store

def register(app, logger, DataUnavailable, DATA_DIR, _using_default_snapshot, load_cases, normalize_case, serialize_case, _cached_case_intelligence_tags, _ki_case_id, fmt_dt, fmt_secs, _request_issue_categories, _workspace_can_move, _case_telegram_media, _normalize_case_notes, _current_viewer_role, _workspace_can_manage, _load_role_permissions, _workspace_actor_read, _request_expense_types=None):
    @app.route("/api/case")
    def api_case_detail():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        case_id = request.args.get("id","").strip()
        if not case_id: return jsonify({"error":"no id"}), 400
        started = perf_counter()
        lookup_ms = serialize_ms = expense_ms = intelligence_ms = 0.0
        try:
            if _using_default_snapshot() and case_store._storage_dir().resolve() == DATA_DIR.resolve():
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
            lookup_ms = (perf_counter() - started) * 1000
            for c in matches:
                if c:
                    phase_start = perf_counter()
                    data = serialize_case(c)
                    serialize_ms = (perf_counter() - phase_start) * 1000
                    from backend.ai.fleet_expenses import resolve_case_expense
                    phase_start = perf_counter()
                    data['expense_resolution'] = resolve_case_expense(c)
                    expense_ms = (perf_counter() - phase_start) * 1000
                    phase_start = perf_counter()
                    try:
                        ki_tags = _cached_case_intelligence_tags(wait=False)
                        data["ki_tags"] = ki_tags.get(_ki_case_id(c), [])
                    except Exception:
                        data["ki_tags"] = []
                    finally:
                        intelligence_ms = (perf_counter() - phase_start) * 1000
                    viewer_role = _current_viewer_role(session["user"])
                    can_manage = _workspace_can_manage(c, session["user"])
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
                        "expense_types": _request_expense_types() if callable(_request_expense_types) else None,
                        "board_stage":      c.get("board_stage", ""),
                        "shop_info":        c.get("shop_info", ""),
                        "amount":           c.get("amount", ""),
                        "repair_amount":    c.get("repair_amount", ""),
                        "expenses":         c.get("expenses") if isinstance(c.get("expenses"), list) else [],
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
                        "workspace_history": (c.get("workspace_history") or []) if viewer_role in ("developer", "super_admin") else [],
                        "can_view_history": viewer_role in ("developer", "super_admin"),
                        "is_test": bool(c.get("is_test") or c.get("is_testing")),
                        "test_marked_by_name": c.get("test_marked_by_name") or "",
                        "test_marked_at": fmt_dt(c.get("test_marked_at")),
                        "can_toggle_test": viewer_role == "developer",
                        "can_manage": can_manage,
                        "can_comment": (not bool(c.get("is_test") or c.get("is_testing"))) or (viewer_role == "developer"),
                        "can_pin": can_manage,
                        "can_moderate": (viewer_role in ("developer", "super_admin")) and ((not bool(c.get("is_test") or c.get("is_testing"))) or (viewer_role == "developer")),
                        "viewer_role": viewer_role,
                        "viewer_id": str(session["user"]["id"]),
                    })
                    from backend.storage.case_store import case_delete_permissions, workspace_revision
                    has_cases_perm = "cases" in _load_role_permissions().get(data["viewer_role"], [])
                    can_del_board, can_del_perm = case_delete_permissions(c, data["viewer_role"], has_cases_access=has_cases_perm)
                    data["can_delete_board"] = can_del_board
                    data["can_delete_permanent"] = can_del_perm
                    edit_actor, _ = _workspace_actor_read()
                    data["can_edit"] = bool(edit_actor and case_store.workspace_can_edit(c, edit_actor))
                    if data["can_edit"]:
                        data["edit_base_fields"] = case_store.workspace_edit_base(c)
                    data["revision"] = workspace_revision(c)
                    version = request.args.get("field_version", "").strip()
                    if version:
                        from backend.storage import case_versions, db
                        if not (data["can_edit"] or data["can_view_history"]):
                            return jsonify({"error":"Access denied."}), 403
                        with db.read_conn(DATA_DIR) as conn:
                            changes = case_versions.read(conn, c["id"], version, data["viewer_id"], data["can_view_history"])
                        if not changes:
                            return jsonify({"error":"Version unavailable."}), 404
                        return jsonify({"field_version": version, "changes": changes,
                                        "revision": data["revision"], "can_edit": data["can_edit"],
                                        "current": {k: case_versions.snapshot(c)[k] for k in changes}})
                    response = jsonify(data)
                    total_ms = (perf_counter() - started) * 1000
                    if total_ms >= 500:
                        logger.warning("case_detail_slow total_ms=%.1f lookup_ms=%.1f serialize_ms=%.1f expense_ms=%.1f intelligence_ms=%.1f", total_ms, lookup_ms, serialize_ms, expense_ms, intelligence_ms)
                    return response
            return jsonify({"error":"not found"}), 404
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_case error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500



    return api_case_detail
