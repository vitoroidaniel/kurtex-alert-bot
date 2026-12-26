"""Apply a maintenance report consistently in both case repositories."""
import hashlib
import re

from backend.core.test_case_rules import TEST_LANE_STAGE, should_auto_move_to_test_lane


def apply_report(case, data, report_text, media, stamp, *, delivery_receipt=None):
    if not isinstance(data, dict) or not isinstance(media, list):
        raise ValueError("Invalid report")
    if delivery_receipt is not None:
        if not isinstance(delivery_receipt, str) or not re.fullmatch(r"-?[0-9]{1,20}:[1-9][0-9]{0,19}", delivery_receipt):
            raise ValueError("Invalid Telegram report receipt")
        receipts = case.get("telegram_report_receipts", [])
        if not isinstance(receipts, list):
            raise ValueError("Invalid stored Telegram report receipts")
        fingerprint = hashlib.sha256(delivery_receipt.encode("ascii")).hexdigest()
        if fingerprint in receipts:
            return False
        case["telegram_report_receipts"] = [*receipts, fingerprint]

    for field in ("vehicle_type", "unit_number", "load_type", "location", "priority",
                  "pickup", "delivery", "comments", "setpoint", "current_temp", "temp_recorder"):
        case[field] = data.get("load" if field == "load_type" else field, "")
    case.update(
        report_driver=data.get("driver", ""), issue_text=data.get("issue", ""),
        report_text=report_text, report_data=dict(data), media=media, reported_at=stamp, updated_at=stamp,
    )
    if case.get("status") != "done" and not case.get("closed_at"):
        case["status"] = "reported"
        if not case.get("notes"):
            case["notes"] = "case reported"
        if not case.get("board_stage") and not case.get("test_lane_overridden") and should_auto_move_to_test_lane(case):
            case["board_stage"] = TEST_LANE_STAGE
    return True
