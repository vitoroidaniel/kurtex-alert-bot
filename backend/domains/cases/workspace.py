"""Idempotent Live Board case changes and authorization."""
from __future__ import annotations
import json
from typing import Optional
from backend.core.app_time import utc_now
from backend.core.test_case_rules import TEST_LANE_STAGE
from backend.core.test_case_rules import should_auto_move_to_test_lane
from backend.storage import db
from backend.database.repositories.case_writes import select_case_payload, remove_case_alert


def register_workspace(_storage_dir, _upsert_case_row, now_iso, _close_record, is_maintenance_report, workspace_revision, get_case):
    def _record_workspace_move(conn, actor, case_id, payload):
        now = int(utc_now().timestamp())
        conn.execute("DELETE FROM workspace_move_receipts WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT INTO workspace_move_receipts(actor_id, operation_id, case_id, fingerprint, expires_at) "
            "VALUES (?,?,?,?,?)",
            (str(actor["id"]), payload["operation_id"], case_id, payload["operation_fingerprint"], now + 86400),
        )


    def workspace_write(actor: dict, payload: dict, case_id: Optional[str] = None) -> dict:
        """Authorized report writes under transactional isolation."""
        storage_dir = _storage_dir()
        should_review = False
        written_case = None
        # Creation, idempotency receipts and mentions can touch several domains.
        # Keep the stronger barrier for those; other edits lock only their case.
        scoped_id = case_id if case_id is not None and not payload.get("operation_id") and payload.get("action") != "note" else None
        with db.write_tx(storage_dir, case_id=scoped_id) as conn:
            now = now_iso()
            if case_id is None:
                existing_row = conn.execute(
                    "SELECT data_json FROM cases WHERE workspace_request_id=? AND created_by_id=?",
                    (payload["request_id"], str(actor["id"])),
                ).fetchone()
                if existing_row:
                    return json.loads(existing_row["data_json"])
                if payload.get("unassigned"):
                    target = {"id": None, "name": "", "username": ""}
                else:
                    target = payload.get("target_agent") or {
                        "id": actor["id"],
                        "name": actor["name"],
                        "username": actor.get("username", ""),
                    }
                case = {
                    "id":                   payload["id"],
                    "driver_name":          payload["driver"],
                    "driver_username":      "",
                    "group_name":           payload.get("group", ""),
                    "description":          payload["issue"],
                    "opened_at":            now,
                    "reported_at":          now,
                    "updated_at":           now,
                    "assigned_at":          now if target["id"] is not None else None,
                    "closed_at":            None,
                    "agent_id":             target["id"],
                    "agent_name":           target["name"],
                    "agent_username":       target.get("username", ""),
                    "board_stage":          str(payload.get("board_stage") or ""),
                    "status":               "reported",
                    "vehicle_type":         payload["vehicle_type"],
                    "unit_number":          payload["unit_number"],
                    "report_driver":        payload["driver"],
                    "issue_text":           payload["issue"],
                    "location":             payload.get("location", ""),
                    "priority":             payload["priority"],
                    "load_type":            payload.get("load_type", ""),
                    "pickup":               payload.get("pickup", ""),
                    "delivery":             payload.get("delivery", ""),
                    "setpoint":             payload.get("setpoint", ""),
                    "current_temp":         payload.get("current_temp", ""),
                    "temp_recorder":        payload.get("temp_recorder", ""),
                    "part_number":          payload.get("part_number", ""),
                    "issue_category":       payload.get("issue_category", ""),
                    "issue_category_source": payload.get("issue_category_source", "manual" if payload.get("issue_category") else "ai"),
                    "comments":             payload.get("comments", ""),
                    "notes":                None,
                    "media":                [],
                    "source":               "workspace",
                    "created_by_id":        actor["id"],
                    "workspace_request_id": payload["request_id"],
                    "report_data":          {**payload, "load": payload.get("load_type", "")},
                }
                if not case["board_stage"] and should_auto_move_to_test_lane(case):
                    case["board_stage"] = TEST_LANE_STAGE
                    case.setdefault("workspace_history", []).append({
                        "action": "stage",
                        "author": "Auto-Sort",
                        "from": "",
                        "to": TEST_LANE_STAGE,
                        "created_at": now,
                    })
                else:
                    should_review = True
            else:
                row = select_case_payload(conn, case_id)
                if not row:
                    raise LookupError("Case not found.")
                case = json.loads(row["data_json"])
                if payload["action"] not in ("reassign", "stage", "move", "rank", "set_test") and not is_maintenance_report(case):
                    raise LookupError("Maintenance report not found. Awaiting Telegram report.")
                action = payload["action"]
                actor_role = str(actor.get("role") or "").lower()
                is_dev = actor_role == "developer"
                case_is_test = bool(case.get("is_test") or case.get("is_testing"))
                if action == "set_test":
                    if not is_dev:
                        raise PermissionError("Only developers can mark or unmark test cases.")
                elif case_is_test and not is_dev:
                    raise PermissionError("This case is marked as Test and is read-only for non-developers.")
                collaboration = action in ("note", "note_edit", "note_delete", "note_pin")
                board_movement = action in ("move", "reassign", "stage", "rank")
                is_unassigned = not case.get("agent_id") or str(case.get("agent_id")).strip().lower() in ("", "none", "unassigned", "0")
                if action != "set_test" and not collaboration and not board_movement and actor["role"] not in ("developer", "super_admin") and str(case.get("agent_id")) != str(actor["id"]) and not is_unassigned:
                    raise PermissionError("Only the assigned agent or a manager can update this case.")
                operation_id = payload.get("operation_id")
                if operation_id:
                    receipt = conn.execute(
                        "SELECT case_id, fingerprint FROM workspace_move_receipts "
                        "WHERE actor_id=? AND operation_id=?",
                        (str(actor["id"]), operation_id),
                    ).fetchone()
                    if receipt:
                        if receipt["case_id"] != case_id or receipt["fingerprint"] != payload["operation_fingerprint"]:
                            raise ValueError("This board operation ID was already used for another change.")
                        return case
                already_closed = action == "close" and case.get("status") == "done"
                already_open = action == "reopen" and case.get("status") != "done" and not case.get("closed_at")
                if already_closed or already_open:
                    if operation_id:
                        _record_workspace_move(conn, actor, case_id, payload)
                    return case
                if action != "set_test" and payload.get("revision") != workspace_revision(case):
                    # Allow field-level atomic merge when editing non-overlapping fields, or fractional rank updates.
                    can_merge = False
                    if not operation_id and (action == "rank" or payload.get("allow_concurrent_move")):
                        can_merge = True
                    elif action == "edit" and isinstance(payload.get("base_fields"), dict):
                        base_fields = payload["base_fields"]
                        fields_to_write = payload.get("fields") or {}
                        can_merge = bool(fields_to_write) and all(
                            str(case.get(k) or "") == str(base_fields.get(k) or "")
                            for k in fields_to_write
                        )
                    if not can_merge:
                        raise ValueError("This report changed. Refresh its details before saving again.")
                if action not in ("reopen", "set_test") and (case.get("status") not in ("open", "assigned", "reported") or case.get("closed_at")):
                    raise ValueError("This report is already closed.")
                if payload["action"] == "close":
                    _close_record(case)
                    case.update({"closed_by_id": actor["id"], "closed_by_name": actor["name"]})
                    remove_case_alert(conn, case_id)
                elif action == "reopen":
                    prev_closed_by = str(case.get("closed_by_name") or "").strip()
                    case.update({
                        "status": "reported",
                        "reported_at": case.get("reported_at") or now,
                        "closed_at": None,
                        "closed_by_id": None,
                        "closed_by_name": None,
                        "resolution_secs": None,
                        "reopened_at": now,
                        "reopened_by_id": actor["id"],
                        "reopened_by_name": actor["name"],
                    })
                    if payload.get("board_rank") is not None:
                        case["board_rank"] = float(payload["board_rank"])
                    if payload.get("unassign"):
                        case.update({
                            "agent_id": None,
                            "agent_name": "Unassigned",
                            "agent_username": "",
                        })
                    elif isinstance(payload.get("target"), dict) and payload["target"].get("id") is not None:
                        target = payload["target"]
                        case.update({
                            "agent_id": target["id"],
                            "agent_name": target["name"],
                            "agent_username": target.get("username", ""),
                            "assigned_at": now,
                            "reassigned": True,
                        })
                    if "stage" in payload and payload["stage"] is not None:
                        case["board_stage"] = str(payload["stage"] or "")
                    case.setdefault("workspace_history", []).append({
                        "action": "reopen",
                        "author": actor["name"],
                        "author_id": str(actor["id"]),
                        "created_at": now,
                        "from": "done",
                        "to": "reported",
                        **({"closed_by": prev_closed_by} if prev_closed_by else {}),
                    })
                elif action == "set_test":
                    next_test = bool(payload.get("is_test"))
                    prev_test = bool(case.get("is_test") or case.get("is_testing"))
                    case["is_test"] = next_test
                    case.pop("is_testing", None)
                    if next_test:
                        case["test_marked_by_id"] = str(actor.get("id") or "")
                        case["test_marked_by_name"] = actor.get("name") or "Developer"
                        case["test_marked_at"] = now
                    else:
                        case["test_marked_by_id"] = ""
                        case["test_marked_by_name"] = ""
                        case["test_marked_at"] = None
                    if next_test != prev_test:
                        case.setdefault("workspace_history", []).append({
                            "action": "test_marked" if next_test else "test_unmarked",
                            "author": actor["name"],
                            "author_id": str(actor["id"]),
                            "created_at": now,
                        })
                elif action == "rank":
                    case["board_rank"] = float(payload.get("board_rank") or 0.0)
                elif action == "note":
                    import uuid
                    text = payload.get("text", "")
                    file_ids = payload.get("file_ids", [])
                    existing_files = {str(f.get("id")) for f in case.get("workspace_attachments", []) if isinstance(f, dict)}
                    if not set(file_ids).issubset(existing_files):
                        raise ValueError("An attachment is no longer available. Refresh the case.")
                    notes = case.setdefault("workspace_notes", [])
                    reply = payload.get("reply_to_id", "")
                    if reply and not any(n.get("id", "legacy-" + str(i)) == reply and not n.get("deleted_at") for i,n in enumerate(notes) if isinstance(n, dict)):
                        raise ValueError("The replied-to comment is no longer available.")
                    note_id = uuid.uuid4().hex
                    # Resolve @usernames or @names against the active roster in the same transaction.
                    import re
                    found = {x.casefold() for x in re.findall(r"(?<!\w)@([\w.-]{2,40})", text)}
                    users = conn.execute("SELECT id,name,username FROM users").fetchall() if found else []
                    mentions = []
                    for u in users:
                        uname = str(u["username"] or "").lstrip("@").strip().casefold()
                        name_raw = str(u["name"] or "").strip()
                        name_fold = name_raw.casefold()
                        name_slug = re.sub(r"\s+", "_", name_raw).casefold()
                        first_token = name_raw.split()[0].casefold() if name_raw else ""
                        if any(tok and tok in found for tok in (uname, name_fold, name_slug, first_token)):
                            mentions.append({"id": str(u["id"]), "name": u["name"]})
                    notes.append({"id": note_id, "text": text, "author": actor["name"],
                                  "author_id": str(actor["id"]), "author_role": actor.get("role", "agent"),
                                  "created_at": now,
                                  "reply_to_id": reply or None, "file_ids": list(file_ids),
                                  "mentions": mentions, "pinned": False})
                    for mentioned in mentions:
                        if mentioned["id"] == str(actor["id"]):
                            continue
                        nid = "mention-" + uuid.uuid4().hex
                        notification = {"id": nid, "user": mentioned["id"], "kind": "mention",
                                        "title": actor["name"] + " mentioned you",
                                        "message": "In a Live Board case for unit " + str(case.get("unit_number") or "Unknown")[:70],
                                        "case_id": case_id, "seen": False, "created_at": now}
                        conn.execute("INSERT INTO notifications(id,user_key,created_at,seen,data_json) VALUES(?,?,?,?,?)",
                                     (nid, mentioned["id"], now, 0, json.dumps(notification, ensure_ascii=False)))
                    history_note = {
                        "action": "note",
                        "author": actor["name"],
                        "author_id": str(actor["id"]),
                        "note_id": note_id,
                        "created_at": now,
                        "preview": (text or "").strip()[:140],
                    }
                    if file_ids:
                        history_note["file_count"] = len(file_ids)
                    case.setdefault("workspace_history", []).append(history_note)
                elif action in ("note_edit", "note_delete", "note_pin"):
                    notes = case.setdefault("workspace_notes", [])
                    note_id = payload.get("note_id", "")
                    index = payload.get("index", -1)
                    if note_id:
                        index = next((i for i,n in enumerate(notes) if isinstance(n, dict) and
                                      n.get("id", "legacy-" + str(i)) == note_id), -1)
                    if not isinstance(index, int) or not 0 <= index < len(notes) or not isinstance(notes[index], dict):
                        raise ValueError("Comment no longer exists. Refresh the case.")
                    note = notes[index]
                    if note.get("deleted_at"):
                        raise ValueError("This comment was already deleted.")
                    manager = actor["role"] in ("developer", "super_admin")
                    own = bool(note.get("author_id")) and str(note["author_id"]) == str(actor["id"])
                    if action in ("note_edit", "note_delete") and not (own or manager):
                        raise PermissionError("You can edit or delete only your own comments.")
                    if action == "note_pin" and not (manager or str(case.get("agent_id")) == str(actor["id"])):
                        raise PermissionError("Only the assigned agent or a manager can pin comments.")
                    note_preview = str(note.get("text") or "").strip()[:140]
                    if action == "note_edit":
                        if not payload.get("text", "").strip() and not note.get("file_ids"):
                            raise ValueError("A comment must contain text or an attachment.")
                        note["text"] = payload["text"]
                        note["edited_at"] = now
                        note_preview = str(payload["text"] or "").strip()[:140]
                    elif action == "note_delete":
                        note["text"] = ""
                        note["file_ids"] = []
                        note["deleted_at"] = now
                        note["deleted_by"] = actor["name"]
                        note["pinned"] = False
                    else:
                        note["pinned"] = bool(payload["pinned"])
                    case.setdefault("workspace_history", []).append({
                        "action": action,
                        "author": actor["name"],
                        "author_id": str(actor["id"]),
                        "note_id": note.get("id", "legacy-" + str(index)),
                        "created_at": now,
                        "preview": note_preview,
                        **({"pinned": bool(note["pinned"])} if action == "note_pin" else {}),
                    })
                elif payload["action"] in ("reassign", "move"):
                    target = payload["target"]
                    has_rank = payload.get("board_rank") is not None
                    if str(case.get("agent_id")) == str(target["id"]) and (
                        payload["action"] != "move" or (case.get("board_stage") or "") == payload["stage"]
                    ) and not has_rank:
                        return dict(case)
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
                elif payload["action"] == "edit":
                    fields = dict(payload["fields"])
                    if "issue_category" in fields and "issue_category_source" not in fields:
                        fields["issue_category_source"] = "manual" if str(fields.get("issue_category") or "").strip() else "ai"
                    new_load = fields.get(
                        "load_type",
                        case.get("load_type") or (case.get("report_data") or {}).get("load", ""),
                    )
                    new_equipment = fields.get("vehicle_type", case.get("vehicle_type", ""))
                    if new_load == "Empty":
                        fields.update({key: "" for key in ("pickup", "delivery", "setpoint", "current_temp", "temp_recorder")})
                    elif new_load == "" or new_equipment != "reefer":
                        fields.update({key: "" for key in ("setpoint", "current_temp", "temp_recorder")})
                    edit_changes = []
                    for key, new_val in fields.items():
                        old_raw = case.get(key)
                        if old_raw is None and key == "load_type" and isinstance(case.get("report_data"), dict):
                            old_raw = case["report_data"].get("load")
                        old_str = str(old_raw or "").strip()
                        new_str = str(new_val or "").strip()
                        if old_str != new_str:
                            edit_changes.append({"field": key, "from": old_str[:140], "to": new_str[:140]})
                    case.update(fields)
                    if isinstance(case.get("report_data"), dict):
                        for key, value in fields.items():
                            report_key = {"report_driver": "driver", "load_type": "load", "group_name": "group"}.get(key, key)
                            if report_key in case["report_data"]:
                                case["report_data"][report_key] = value
                    if (
                        not (case.get("board_stage") or "")
                        and not case.get("test_lane_overridden")
                        and should_auto_move_to_test_lane(case)
                    ):
                        case["board_stage"] = TEST_LANE_STAGE
                        case.setdefault("workspace_history", []).append({
                            "action": "stage",
                            "author": "Auto-Sort",
                            "from": "",
                            "to": TEST_LANE_STAGE,
                            "created_at": now,
                        })
                    elif (
                        not (case.get("board_stage") or "")
                        and not case.get("test_lane_overridden")
                    ):
                        should_review = True
                case["updated_at"] = now
                if action not in ("reassign", "stage", "move", "rank", "reopen", "note", "note_edit", "note_delete", "note_pin", "set_test"):
                    history_entry = {
                        "action": action, "author": actor["name"], "author_id": str(actor.get("id") or ""), "created_at": now,
                        "fields": sorted(payload.get("fields", {})) if action == "edit" else [],
                    }
                    if action == "edit" and edit_changes:
                        history_entry["changes"] = edit_changes
                    case.setdefault("workspace_history", []).append(history_entry)
            evt = "created" if case_id is None else str(payload.get("action") or "updated")
            _upsert_case_row(
                conn,
                case,
                event_type=evt,
                actor_id=str(actor.get("id") or ""),
                actor_name=str(actor.get("name") or ""),
            )
            if case_id is not None and payload.get("operation_id"):
                _record_workspace_move(conn, actor, case_id, payload)
            written_case = dict(case)
        if should_review and written_case and written_case.get("id"):
            from backend.core.test_case_ai import schedule_test_case_review

            schedule_test_case_review(str(written_case["id"]), written_case, storage_dir=storage_dir)
            refreshed = get_case(str(written_case["id"]))
            if isinstance(refreshed, dict):
                return refreshed
        return written_case

    return (_record_workspace_move, workspace_write)
