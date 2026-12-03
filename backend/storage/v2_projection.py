"""Pure transformations for the V2 rehearsal. Original JSON is never changed."""
import json
import math
from backend.core.app_time import chicago_date_str, parse_timestamp
from backend.core.repair_spend import amount_cents
from backend.core.test_case_rules import is_auto_test_report

def text(value):
    return str(value) if value is not None else ""

def case_projection(case_id, raw):
    if not isinstance(raw, dict) or text(raw.get("id")) != case_id:
        raise ValueError("Case identity mismatch")
    amount = raw.get("amount")
    if amount is None or not text(amount).strip():
        amount = raw.get("repair_amount")
    simulated = bool(raw.get("synthetic_dataset") or case_id.startswith(("stg-load-v1-", "stg-capacity-v2-")))
    testing = bool(raw.get("is_test") or raw.get("is_testing") or
                   text(raw.get("board_stage")).lower() == "test" or is_auto_test_report(raw))
    stamp = chicago_date_str(raw.get("reported_at")) or chicago_date_str(raw.get("opened_at")) or None
    def children(key):
        value = raw.get(key)
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("Unexpected case child collection: " + key)
        return value
    notes = children("workspace_notes")
    files = children("workspace_attachments")
    media = children("media")
    history = children("workspace_history")
    try:
        rank = float(raw.get("board_rank") or 0)
        if not math.isfinite(rank):
            rank = 0.0
    except (TypeError, ValueError, OverflowError):
        rank = 0.0
    summary = (case_id, text(raw.get("status") or "open"), text(raw.get("board_stage")),
               text(raw.get("agent_id")), text(raw.get("unit_number")), text(raw.get("report_driver") or raw.get("driver_name")),
               text(raw.get("vehicle_type")).lower(), text(raw.get("shop_info")), text(raw.get("issue_category")),
               stamp, parse_timestamp(raw.get("opened_at")), parse_timestamp(raw.get("closed_at")),
               amount_cents(amount), simulated, testing, bool(raw.get("board_hidden")),
               sum(isinstance(n,dict) and not n.get("deleted_at") for n in notes), len(files)+len(media),
               rank, text(raw.get("priority") or "normal"), text(raw.get("issue_text") or raw.get("description")),
               parse_timestamp(raw.get("updated_at")))
    def rows(items, source):
        for ordinal, item in enumerate(items):
            obj = item if isinstance(item,dict) else {}
            # Keep the original shape and ordinal, even if a historical child lacks an ID.
            common = (case_id, source, ordinal, text(obj.get("id")), text(obj.get("category")),
                      text(obj.get("created_at")), json.dumps(item, ensure_ascii=False, separators=(",",":")))
            if source == "workspace_notes":
                yield common + (text(obj.get("author_id")), text(obj.get("author")), text(obj.get("text")),
                                text(obj.get("reply_to_id")), bool(obj.get("pinned")),
                                text(obj.get("edited_at")), text(obj.get("deleted_at")))
            elif source in ("workspace_attachments", "media"):
                try:
                    size = int(obj.get("size") if obj.get("size") is not None else obj.get("file_size"))
                    size = size if 0 <= size <= 9223372036854775807 else None
                except (TypeError, ValueError, OverflowError):
                    size = None
                yield common + (text(obj.get("name") or obj.get("file_name")), size,
                                text(obj.get("extension")), text(obj.get("proof_type")),
                                text(obj.get("file_id")), text(obj.get("uploaded_by_id")))
            else:
                yield common + (text(obj.get("action")), text(obj.get("author_id")), text(obj.get("author")),
                                text(obj.get("from")), text(obj.get("to")))
    return summary, list(rows(notes,"workspace_notes")), list(rows(files,"workspace_attachments"))+list(rows(media,"media")), list(rows(history,"workspace_history"))
