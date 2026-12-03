"""case serialization: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
from flask import g
from flask import has_app_context
from flask import session


def register_case_serialization(*,
    _workspace_can_move,
    logger,
    data_dir,
    fmt_dt,
    case_local_date,
    fmt_secs,
    is_testing,
):
    def _request_issue_categories():
        from backend.storage.board_order import DEFAULT_ISSUE_CATEGORIES, read_issue_categories
        if has_app_context():
            cached = getattr(g, "_cached_issue_categories", None)
            if cached is not None:
                return cached
            try:
                cats = read_issue_categories(data_dir())
            except Exception:
                cats = list(DEFAULT_ISSUE_CATEGORIES)
            g._cached_issue_categories = cats
            return cats
        try:
            return read_issue_categories(data_dir())
        except Exception:
            return list(DEFAULT_ISSUE_CATEGORIES)


    def _resolve_case_category(c):
        from backend.storage.board_order import infer_issue_category
        raw_cat = str(c.get("issue_category") or "").strip()
        raw_src = str(c.get("issue_category_source") or "").strip().lower()
        if raw_cat:
            return raw_cat, (raw_src if raw_src in ("ai", "manual") else "manual")
        try:
            inferred = infer_issue_category(c, _request_issue_categories())
        except Exception:
            inferred = ""
        return inferred, ("ai" if inferred else "")


    def serialize_case(c):
        try:
            issue_cat, issue_cat_src = _resolve_case_category(c)
            return {
                "id":          (c.get("id") or "")[:8],
                "full_id":     c.get("id") or "",
                "driver":      c.get("driver_name") or "вЂ”",
                "group":       str(c.get("group_name") or c.get("group") or "").strip().replace("вЂ”", "—") or "—",
                "agent":       c.get("agent_name") or "вЂ”",
                "agent_id":    c.get("agent_id"),
                "can_reassign": _workspace_can_move(c, session.get("user") or {}) if session.get("user") else False,
                "load_type":   c.get("load_type") or (c.get("report_data") or {}).get("load") or "",
                "issue_category": issue_cat,
                "issue_category_source": issue_cat_src,
                "board_stage": c.get("board_stage") or "",
                "board_rank":  float(c.get("board_rank") or 0.0),
                "pickup":      c.get("pickup") or "",
                "delivery":    c.get("delivery") or "",
                "shop_info":   c.get("shop_info") or "",
                "part_number": c.get("part_number") or "",
                "amount":      c.get("amount") or "",
                "report_driver": c.get("report_driver") or c.get("driver_name") or "",
                "unit_number": c.get("unit_number") or "",
                "vehicle_type": (c.get("vehicle_type") or "").lower(),
                "issue_text": c.get("issue_text") or "",
                "priority": c.get("priority") or "normal",
                "card_color": c.get("card_color") or "",
                "location": c.get("location") or "",
                "notes_count": int(bool(c.get("comments") or (c.get("notes") and c.get("notes") != "case reported"))) + len(c.get("workspace_notes") or []),
                "attachment_count": len(c.get("media") or []) + len(c.get("workspace_attachments") or []),
                "proofs_count": sum(1 for a in (c.get("workspace_attachments") or []) if isinstance(a, dict) and str(a.get("category") or "").lower() == "proof"),
                "status":      c.get("status") or "open",
                "source":      c.get("source") or "telegram",
                "is_test":     bool(c.get("is_test") or c.get("is_testing")),
                "closed_in_workspace": any(isinstance(h,dict) and h.get("action")=="close" for h in (c.get("workspace_history") or [])),
                "opened":      fmt_dt(c.get("opened_at")),
                "closed":      fmt_dt(c.get("closed_at")),
                "opened_raw":  case_local_date(c),
                "reported": fmt_dt(c.get("reported_at") or c.get("opened_at")) if (c.get("reported_at") or c.get("status") == "reported" or c.get("report_data") or (c.get("unit_number") and c.get("issue_text"))) else "",
                "response":    fmt_secs(c.get("response_secs")),
                "description": (c.get("description") or "")[:200],
                "notes":       c.get("notes") or "",
                "reassigned":  bool(c.get("reassigned")),
            }
        except Exception as e:
            logger.error(f"serialize_case error: {e}")
            return {"id":"?","full_id":"","driver":"вЂ”","group":"вЂ”","agent":"вЂ”",
                    "status":"open","opened":"вЂ”","closed":"вЂ”","opened_raw":"",
                    "response":"вЂ”","description":"","notes":"","reassigned":False}



    # в”Ђв”Ђ Kurtex AI / Cloudflare Workers AI в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ

    return (
        _request_issue_categories,
        _resolve_case_category,
        serialize_case,
    )
