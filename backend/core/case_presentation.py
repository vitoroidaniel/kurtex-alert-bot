"""Common case list projection. Callers supply authorization and category policy."""
from backend.core.agent_identity import saved_name
from backend.core.app_time import chicago_timestamp, chicago_date_str

def fmt_dt(iso):
    if not iso: return "вЂ”"
    try:
        dt = chicago_timestamp(iso)
        return dt.strftime("%b %d %H:%M") if dt else "вЂ”"
    except: return str(iso)[:16]

def fmt_secs(secs):
    if secs is None: return "вЂ”"
    secs = int(secs)
    if secs < 60: return f"{secs}s"
    if secs < 3600: return f"{secs//60}m {secs%60}s"
    return f"{secs//3600}h {(secs%3600)//60}m"

def case_local_date(c):
    """The case's opened_at date, converted to America/Chicago (naive timestamps are assumed UTC)."""
    iso = c.get("opened_at") if isinstance(c, dict) else c
    if not iso: return ""
    return chicago_date_str(iso) or (iso or "")[:10]

def serialize_case(c, *, resolve_category, can_reassign, logger, agent_person=saved_name):
    try:
        issue_cat, issue_cat_src = resolve_category(c)
        return {
            "id":          (c.get("id") or "")[:8],
            "full_id":     c.get("id") or "",
            "driver":      c.get("driver_name") or "вЂ”",
            "group":       str(c.get("group_name") or c.get("group") or "").strip().replace("вЂ”", "—") or "—",
            "agent":       agent_person(c)[2] or "вЂ”",
            "agent_id":    c.get("agent_id"),
            "can_reassign": can_reassign(c),
            "load_type":   c.get("load_type") or (c.get("report_data") or {}).get("load") or "",
            "issue_category": issue_cat,
            "issue_category_source": issue_cat_src,
            "board_stage": c.get("board_stage") or "",
            "board_rank":  float(c.get("board_rank") or 0.0),
            "pickup":      c.get("pickup") or "",
            "delivery":    c.get("delivery") or "",
            "shop_info":   c.get("shop_info") or "",
            "part_number": c.get("part_number") or "",
            "amount":      c.get("amount") if c.get("amount") is not None else "",
            "repair_amount": c.get("repair_amount", ""),
            "expenses":    c.get("expenses") if isinstance(c.get("expenses"), list) else [],
            "report_driver": c.get("report_driver") or c.get("driver_name") or "",
            "unit_number": c.get("unit_number") or "",
            "unit_equipment": c.get("unit_equipment") or "",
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


def telegram_media_metadata(c, *, previewable=False):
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
                       "previewable": bool(previewable)})
    return result
