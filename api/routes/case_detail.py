"""Case detail HTTP contract shared by the SQLite and PostgreSQL applications."""
from time import perf_counter

from flask import g, jsonify, request, session

from backend.core.case_autosave import workspace_edit_base
from backend.storage.case_versions import snapshot


def register(app, logger, DataUnavailable, DATA_DIR, _using_default_snapshot, load_cases, normalize_case, serialize_case, _cached_case_intelligence_tags, _ki_case_id, fmt_dt, fmt_secs, _request_issue_categories, _workspace_can_move, _case_telegram_media, _normalize_case_notes, _current_viewer_role, _workspace_can_manage, _load_role_permissions, _workspace_actor_read, _request_expense_types=None):
    from backend.storage import case_store

    def lookup(case_id):
        if _using_default_snapshot() and case_store._storage_dir().resolve() == DATA_DIR.resolve():
            raw_case, ambiguous = case_store.get_case_or_prefix(case_id)
            if not ambiguous:
                g.case_data_stale = False
            return normalize_case(raw_case) if raw_case else None, ambiguous

        cases = load_cases()
        matches = [case for case in cases if case["id"] == case_id]
        if not matches:
            matches = [case for case in cases if case["id"].startswith(case_id)]
        return (matches[0] if len(matches) == 1 else None), len(matches) > 1

    def delete_permissions(case, role):
        return case_store.case_delete_permissions(
            case, role, has_cases_access="cases" in _load_role_permissions().get(role, []),
        )

    def can_edit(case, _user):
        actor, _ = _workspace_actor_read()
        return bool(actor and case_store.workspace_can_edit(case, actor))

    def field_changes(case_id, version, viewer_id, can_view_history):
        from backend.storage import case_versions, db
        with db.read_conn(DATA_DIR) as conn:
            return case_versions.read(conn, case_id, version, viewer_id, can_view_history)

    return register_with_lookup(
        app, logger, DataUnavailable, lookup_case=lookup, viewer=lambda: session.get("user"),
        serialize_case=serialize_case, viewer_role=_current_viewer_role,
        intelligence_tags=lambda case: _cached_case_intelligence_tags().get(_ki_case_id(case), []),
        format_date=fmt_dt, format_duration=fmt_secs, issue_categories=_request_issue_categories,
        can_move=_workspace_can_move, telegram_media=_case_telegram_media,
        normalize_notes=_normalize_case_notes, can_manage=_workspace_can_manage,
        delete_permissions=delete_permissions, can_edit=can_edit, revision=case_store.workspace_revision,
        expense_types=_request_expense_types if callable(_request_expense_types) else lambda: None, field_changes=field_changes,
    )


def register_with_lookup(app, logger, data_unavailable, *, lookup_case, viewer, serialize_case,
                         viewer_role, intelligence_tags, format_date, format_duration, issue_categories,
                         can_move, telegram_media, normalize_notes, can_manage, delete_permissions,
                         can_edit, revision, expense_types=None, field_changes=None):
    @app.get("/api/case")
    def api_case_detail():
        user = viewer()
        if not user:
            return jsonify(error="unauthorized"), 401
        case_id = request.args.get("id", "").strip()
        if not case_id:
            return jsonify(error="no id"), 400

        try:
            started = perf_counter()
            c, ambiguous = lookup_case(case_id)
            looked_up = perf_counter()
            if ambiguous:
                return jsonify(error="Ambiguous case ID. Use the full ID."), 409
            if not c:
                return jsonify(error="not found"), 404
            role = viewer_role(user)
            manage = can_manage(c, user)
            before_serialization = perf_counter()
            data = serialize_case(c)
            serialized = perf_counter()
            from backend.ai.fleet_expenses import resolve_case_expense
            data['expense_resolution'] = resolve_case_expense(c)
            resolved = perf_counter()
            try:
                data["ki_tags"] = intelligence_tags(c)
            except Exception:
                data["ki_tags"] = []
            tagged = perf_counter()
            data.update({
                "full_description": c.get("description",""),
                "full_notes":       c.get("notes","") or "",
                "agent_username":   c.get("agent_username",""),
                "assigned_at":      format_date(c.get("assigned_at")),
                "resolution_secs":  format_duration(c.get("resolution_secs")),
                "closed_by_name":   c.get("closed_by_name") or "",
                "reopened_at":      format_date(c.get("reopened_at")),
                "reopened_by_name": c.get("reopened_by_name") or "",
                "vehicle_type":     c.get("vehicle_type",""),
                "unit_number":      c.get("unit_number",""),
                "report_driver":    c.get("report_driver",""),
                "issue_text":       c.get("issue_text",""),
                "load_type":        c.get("load_type", "") or (c.get("report_data") or {}).get("load", ""),
                "issue_category":   data.get("issue_category", ""),
                "issue_category_source": data.get("issue_category_source", ""),
                "issue_categories": issue_categories(),
                **({"expense_types": expense_types()} if expense_types else {}),
                "board_stage":      c.get("board_stage", ""),
                "shop_info":        c.get("shop_info", ""),
                "amount":           c.get("amount", ""),
                "repair_amount":    c.get("repair_amount", ""),
                "expenses":         c.get("expenses") if isinstance(c.get("expenses"), list) else [],
                "agent_id":         c.get("agent_id"),
                "can_reassign":     can_move(c, user),
                "priority":         c.get("priority",""),
                "pickup":           c.get("pickup",""),
                "delivery":         c.get("delivery",""),
                "part_number":      c.get("part_number", "") or (c.get("report_data") or {}).get("part_number", ""),
                "comments":         c.get("comments",""),
                "location":         c.get("location",""),
                "setpoint":         c.get("setpoint",""),
                "current_temp":     c.get("current_temp",""),
                "temp_recorder":    c.get("temp_recorder",""),
                "attachments": telegram_media(c),
                "updated": format_date(c.get("updated_at") or c.get("closed_at") or c.get("reported_at") or c.get("assigned_at") or c.get("opened_at")),
                "card_color": c.get("card_color") or "",
                "workspace_notes": normalize_notes(c.get("workspace_notes") or []),
                "workspace_attachments": c.get("workspace_attachments") or [],
                "workspace_history": (c.get("workspace_history") or []) if role in ("developer", "super_admin") else [],
                "can_view_history": role in ("developer", "super_admin"),
                "is_test": bool(c.get("is_test") or c.get("is_testing")),
                "test_marked_by_name": c.get("test_marked_by_name") or "",
                "test_marked_at": format_date(c.get("test_marked_at")),
                "can_toggle_test": role == "developer",
                "can_manage": manage,
                "can_comment": (not bool(c.get("is_test") or c.get("is_testing"))) or (role == "developer"),
                "can_pin": manage,
                "can_moderate": (role in ("developer", "super_admin")) and ((not bool(c.get("is_test") or c.get("is_testing"))) or (role == "developer")),
                "viewer_role": role,
                "viewer_id": str(user["id"]),
            })
            data["can_delete_board"], data["can_delete_permanent"] = delete_permissions(c, role)
            data["can_edit"] = can_edit(c, user)
            data["revision"] = revision(c)
            if data["can_edit"]:
                data["edit_base_fields"] = workspace_edit_base(c)
            version = request.args.get("field_version", "").strip()
            if version:
                if not (data["can_edit"] or data["can_view_history"]):
                    return jsonify(error="Access denied."), 403
                changes = field_changes(c["id"], version, data["viewer_id"], data["can_view_history"]) if field_changes else None
                if not changes:
                    return jsonify(error="Version unavailable."), 404
                current = snapshot(c)
                return jsonify(field_version=version, changes=changes, revision=data["revision"],
                               can_edit=data["can_edit"], current={key: current[key] for key in changes})
            response = jsonify(data)
            total = perf_counter() - started
            if total >= 0.5:
                logger.warning(
                    "case_detail_slow total_ms=%.1f lookup_ms=%.1f serialize_ms=%.1f expense_ms=%.1f intelligence_ms=%.1f",
                    total * 1000, (looked_up - started) * 1000, (serialized - before_serialization) * 1000,
                    (resolved - serialized) * 1000, (tagged - resolved) * 1000,
                )
            return response
        except data_unavailable:
            raise
        except Exception as exc:
            logger.error("api_case error: %s", type(exc).__name__)
            return jsonify(error="Unable to load data. Please retry."), 500

    return api_case_detail
