"""Storage-independent Live Board transitions.

Called only after request authorization, revision checks and acquisition of the
case write transaction. This module performs no I/O.
"""
import copy
import secrets
import time

from backend.core.test_case_rules import TEST_LANE_STAGE

# Only board-owned fields are restored; notes, files and unrelated edits survive.
_BOARD_UNDO_FIELDS = ("agent_id", "agent_name", "agent_username", "assigned_at",
                      "reassigned", "board_stage", "board_rank", "test_lane_overridden",
                      "status", "closed_at", "is_test", "is_testing")
_BOARD_UNDO_TTL = 20


def _board_undo_snapshot(case):
    return {key: copy.deepcopy(case[key]) for key in _BOARD_UNDO_FIELDS if key in case}


def apply_board_move(case, actor, payload, now):
    """Apply a validated movement payload. False means the move was a no-op."""
    if payload["action"] == "rank":
        case["board_rank"] = float(payload.get("board_rank") or 0.0)
        return True
    if payload["action"] in ("reassign", "move"):
        target = payload["target"]
        has_rank = payload.get("board_rank") is not None
        if str(case.get("agent_id")) == str(target["id"]) and (
            payload["action"] != "move" or (case.get("board_stage") or "") == payload["stage"]
        ) and not has_rank:
            return False
        if has_rank:
            case["board_rank"] = float(payload["board_rank"])
        previous = case.get("agent_name") or "Unassigned"
        owner_changed = str(case.get("agent_id")) != str(target["id"])
        if owner_changed:
            case.update({
                "agent_id": target["id"],
                "agent_name": target["name"],
                "agent_username": target.get("username", ""),
                "assigned_at": now,
                "reassigned": True,
            })
            if case.get("status") == "open":
                case["status"] = "assigned"
            case.setdefault("workspace_history", []).append({
                "action": "reassign", "author": actor["name"], "author_id": str(actor.get("id") or ""),
                "from": previous, "to": target["name"], "created_at": now,
            })
        if payload["action"] == "move" and (case.get("board_stage") or "") != payload["stage"]:
            old_stage = case.get("board_stage") or ""
            case["board_stage"] = payload["stage"]
            if old_stage == TEST_LANE_STAGE and payload["stage"] != TEST_LANE_STAGE:
                case["test_lane_overridden"] = True
            elif payload["stage"] == TEST_LANE_STAGE:
                case.pop("test_lane_overridden", None)
            case.setdefault("workspace_history", []).append({
                "action": "stage", "author": actor["name"], "author_id": str(actor.get("id") or ""),
                "from": old_stage, "to": payload["stage"], "created_at": now,
            })
    elif payload["action"] == "stage":
        previous = case.get("board_stage") or ""
        if payload.get("board_rank") is not None:
            case["board_rank"] = float(payload["board_rank"])
        if payload.get("unassign"):
            prev_owner = case.get("agent_name") or "Unassigned"
            if case.get("agent_id") is not None and str(case.get("agent_id") or "").strip() != "":
                case.update({
                    "agent_id": None,
                    "agent_name": "Unassigned",
                    "agent_username": "",
                })
                case.setdefault("workspace_history", []).append({
                    "action": "reassign", "author": actor["name"], "author_id": str(actor.get("id") or ""),
                    "from": prev_owner, "to": "Unassigned", "created_at": now,
                })
        case["board_stage"] = payload["stage"]
        if previous == TEST_LANE_STAGE and payload["stage"] != TEST_LANE_STAGE:
            case["test_lane_overridden"] = True
        elif payload["stage"] == TEST_LANE_STAGE:
            case.pop("test_lane_overridden", None)
        if previous != payload["stage"]:
            case.setdefault("workspace_history", []).append({
                "action": "stage", "author": actor["name"], "author_id": str(actor.get("id") or ""),
                "from": previous, "to": payload["stage"], "created_at": now,
            })
    else:
        raise ValueError("Unsupported board action")
    return True


def update_undo(case, actor, payload, undo_before):
    action = payload["action"]
    board_movement = action in ("move", "reassign", "stage", "rank")
    undo_after = _board_undo_snapshot(case)
    # A subsequent movement (even one returning to the same lane), rank,
    # close/reopen or changed board field invalidates the prior token.
    if board_movement or action in ("close", "reopen", "set_test") or undo_before != undo_after:
        case.pop("_board_move_undo", None)
    if (payload.get("request_undo") is True and action in ("move", "stage", "reassign")
            and undo_before.get("status") == undo_after.get("status") == "reported"
            and not undo_before.get("closed_at") and not undo_after.get("closed_at")
            and undo_before != undo_after):
        case["_board_move_undo"] = {
            "token": secrets.token_hex(32), "actor": str(actor["id"]),
            "expires_at": time.time() + _BOARD_UNDO_TTL,
            "before": undo_before, "after": undo_after,
        }


def apply_undo(case, actor, token, now, is_maintenance_report):
    """Restore board-owned fields, preserving all other concurrent edits."""
    if not actor.get("id") or actor.get("role") not in ("agent", "manager", "admin", "super_admin", "developer"):
        raise PermissionError("You cannot undo this move.")
    record = case.get("_board_move_undo")
    if not isinstance(record, dict) or not isinstance(record.get("token"), str) or not secrets.compare_digest(record["token"], token):
        raise ValueError("Undo is no longer available for this case.")
    if record.get("actor") != str(actor["id"]):
        raise PermissionError("You can only undo your own move.")
    if time.time() >= record["expires_at"]:
        raise ValueError("Undo expired.")
    if _board_undo_snapshot(case) != record["after"] or case.get("status") != "reported" or case.get("closed_at"):
        raise ValueError("The case moved or changed status after your action. Undo was blocked.")
    if not is_maintenance_report(case) or ((case.get("is_test") or case.get("is_testing")) and actor["role"] != "developer"):
        raise PermissionError("You cannot undo this move.")
    before = record["before"]
    for key in _BOARD_UNDO_FIELDS:
        if key in before:
            case[key] = before[key]
        else:
            case.pop(key, None)
    case.pop("_board_move_undo", None)
    case["updated_at"] = now
    case.setdefault("workspace_history", []).append({
        "action": "undo_move", "author": actor["name"], "author_id": str(actor["id"]),
        "created_at": now, "from": record["after"].get("board_stage") or record["after"].get("agent_name") or "Unassigned",
        "to": before.get("board_stage") or before.get("agent_name") or "Unassigned",
    })
    return case
