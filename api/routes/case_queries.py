"""Case list, search and pagination API. Preserve the current filter contract."""
from flask import jsonify, request, session

from backend.storage.unit_tags import has_unit, unit_tags


def register(app, logger, DataUnavailable, _current_allowed_pages, valid_date, load_cases, chicago_date_str, is_testing, chicago_now, _home_case_attention, case_local_date, today_str, week_start_str, is_history_test_case, _cached_case_intelligence_tags, serialize_case, _ki_case_id, agent_person, *, maintenance_report=None, history_page=None, issue_categories=None, resolve_category=None):
    if maintenance_report is None:
        from backend.storage.case_store import is_maintenance_report as maintenance_report
    if issue_categories is None:
        from api.server import _request_issue_categories as issue_categories
    if resolve_category is None:
        from api.server import _resolve_case_category as resolve_category
    known = {}

    def problem_of(case):
        """The problem category of a case. Reading it from the text takes a moment, so it is kept until the case changes."""
        if case.get("issue_category"):
            return str(case["issue_category"]).strip()
        key, stamp = str(case.get("id")), (case.get("updated_at"), len(case.get("workspace_notes") or []), tuple(issue_categories()))
        found = known.get(key)
        if not found or found[0] != stamp:
            if len(known) > 20000:
                known.clear()
            found = known[key] = (stamp, resolve_category(case)[0])
        return found[1]

    @app.route("/api/cases/categories")
    def api_case_categories():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if "cases" not in _current_allowed_pages(): return jsonify({"error": "You do not have access to Cases."}), 403
        return jsonify(categories=issue_categories())

    @app.route("/api/cases")
    def api_cases():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if "cases" not in _current_allowed_pages():
            return jsonify({"error": "You do not have access to Cases."}), 403
        try:
            f = request.args.get("filter","today")
            search = request.args.get("search","").lower().strip()
            date_filter = request.args.get("date","").strip()
            if date_filter and not valid_date(date_filter): return jsonify({"error":"Invalid date."}), 400
            try:
                offset = max(0, int(request.args.get("offset", 0)))
            except (TypeError, ValueError):
                offset = 0
            try:
                limit = max(1, min(int(request.args.get("limit", 100)), 500))
            except (TypeError, ValueError):
                limit = 100
            # Fast path for plain Case History and the Done lane. Other filters
            # preserve the complete shared Python behavior.
            if history_page is not None and f in ("all","active","missed","workspace_closed","testing") and not any(request.args.get(k) for k in ("search","date","start","end","agent","source","equipment","exclude_test")):
                result=history_page(kind=f,status=request.args.get("status","").strip().lower(),include_test=request.args.get("include_test")=="1",offset=offset,limit=limit)
                rows=[]
                for c in result["cases"]:
                    row=serialize_case(c);row["ki_tags"]=[];rows.append(row)
                return jsonify(cases=rows,total=result["total"],offset=offset,limit=limit,has_more=offset+limit<result["total"],
                    mobile_filters={"start":"","end":"","equipment":""})
            cases = load_cases()
            if f == "workspace":
                if "cases" not in _current_allowed_pages():
                    return jsonify({"error": "You do not have access to cases."}), 403
                # New board starts on Oct 12 Chicago time. Older reports remain in
                # the normal Cases history; editing them must not import them here.
                cases = [c for c in cases if maintenance_report(c) and not c.get("board_hidden") and not c.get("closed_at")
                         and c.get("status") == "reported"
                         and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12"]
            include_test = request.args.get("include_test") == "1"
            if f != "testing" and not (include_test and not search and f in ("workspace", "workspace_closed")):
                cases = [c for c in cases if not is_testing(c)]
            if f in {"home_reported", "home_resolved", "home_attention"}:
                if "cases" not in _current_allowed_pages():
                    return jsonify({"error": "You do not have access to cases."}), 403
                now = chicago_now()
                if f == "home_attention":
                    cases = [c for c in cases if _home_case_attention(c, now)]
                elif f == "home_reported":
                    cases = [c for c in cases if maintenance_report(c) and
                             chicago_date_str(c.get("reported_at") or c.get("opened_at")) == now.date().isoformat()]
                else:
                    cases = [c for c in cases if str(c.get("status") or "").lower() in {"done", "resolved", "closed"}
                             and chicago_date_str(c.get("closed_at")) == now.date().isoformat()]
            if f == "workspace_closed":
                # A closed case belongs here only when a workspace close action was recorded and not cleared from board.
                cases = [c for c in cases if c.get("status") == "done" and not c.get("board_hidden") and
                         any(isinstance(h, dict) and h.get("action") == "close"
                             for h in (c.get("workspace_history") or []))]
            unit_tag = request.args.get("unit_tag", "").strip()
            if unit_tag:
                cases = [c for c in cases if has_unit(c.get("unit_number"), unit_tag)]
            agent_filter = request.args.get("agent", "").strip().casefold()[:120]
            if agent_filter:
                cases = [c for c in cases if agent_filter in (str(c.get("agent_name") or "") + "\n" + agent_person(c)[2]).casefold()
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
            # Optional rolling date and equipment filters are applied before pagination.
            start = request.args.get("start", "").strip()
            end = request.args.get("end", "").strip()
            if (start and not valid_date(start)) or (end and not valid_date(end)) or (start and end and start > end):
                return jsonify(error="Invalid date range"), 400
            if start or end:
                cases = [c for c in cases if (case_local_date(c) or "") and
                         (not start or case_local_date(c) >= start) and
                         (not end or case_local_date(c) <= end)]
            equipment = request.args.get("equipment", "").strip().lower()
            if equipment:
                if equipment not in {"truck", "trailer", "reefer"}:
                    return jsonify(error="Invalid equipment filter"), 400
                cases = [c for c in cases if str(c.get("vehicle_type") or "").lower() == equipment]
            status_f = request.args.get("status","").strip().lower()
            if status_f:
                # Every list shows "assigned" as Open: somebody has it, the report is still missing.
                wanted = {"open", "assigned"} if status_f == "open" else {status_f}
                cases = [c for c in cases if (c.get("status") or "").lower() in wanted]
            if request.args.get("hide") == "missed":
                cases = [c for c in cases if c.get("status") != "missed"]
            category = request.args.get("category", "").strip()[:120]
            if category:
                cases = [c for c in cases if problem_of(c) == category]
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
                row["unit_tags"] = unit_tags(row.get("unit_number"))
                serialized.append(row)
            return jsonify({
                "cases": serialized, "unit_tag": unit_tag,
                "total": total, "offset": offset, "limit": limit,
                "has_more": offset + limit < total,
                "mobile_filters": {"start": start, "end": end, "equipment": equipment},
            })
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_cases error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500



    return api_cases
