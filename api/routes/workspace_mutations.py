"""Shared authenticated workspace HTTP mutations for both storage engines.

Request validation, response shape, expense clearing protection and error
semantics are kept identical. No legacy application or database imports.
"""
import re
import time
import uuid
from decimal import Decimal,InvalidOperation
from flask import jsonify,request
from backend.core.case_autosave import workspace_edit_base
from backend.core.issue_categories import infer_issue_category

def register(app,logger,*,actor_lookup,issue_categories,allowed_stage,users,
             resolve_active_agent,serialize_case,normalize_notes,workspace_revision,
             write_case,undo_case,expense_options=None):
    @app.route("/api/workspace/cases", methods=["POST"])
    @app.route("/api/workspace/cases/<case_id>", methods=["PATCH"])
    def api_workspace_write(case_id=None):
        actor, error = actor_lookup()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "A report is required."}), 400
        try:
            def text(key, required=False, maximum=2000):
                value = data.get(key, "")
                if not isinstance(value, str) or len(value.strip()) > maximum or (required and not value.strip()):
                    raise ValueError("Check the " + key.replace("_", " ") + " field.")
                return value.strip()

            if case_id is None:
                limits = {
                    "unit_number": 120,
                    "driver": 120,
                    "issue": 4000,
                    "group": 120,
                    "location": 2000,
                    "comments": 4000,
                    "request_id": 120,
                    "load_type": 40,
                    "pickup": 500,
                    "delivery": 500,
                    "setpoint": 80,
                    "current_temp": 80,
                    "temp_recorder": 16,
                    "part_number": 120,
                    "issue_category": 120,
                }
                payload = {
                    key: text(key, key in ("unit_number", "driver", "issue", "request_id"), maximum)
                    for key, maximum in limits.items()
                }
                if payload.get("issue_category"):
                    payload["issue_category_source"] = "manual"
                else:
                    payload["issue_category"] = infer_issue_category(
                        {"issue_text": payload.get("issue", ""), "vehicle_type": data.get("vehicle_type", "")},
                        issue_categories(),
                    )
                    payload["issue_category_source"] = "ai"
                if payload["load_type"] not in ("", "JBS Load", "Meijer Load", "Broker Load", "OpenDeck", "Empty"):
                    raise ValueError("Choose a valid load type.")
                if payload["temp_recorder"] not in ("", "Yes", "No"):
                    raise ValueError("Choose a valid temperature recorder value.")
                if payload["load_type"] == "Empty":
                    for key in ("pickup", "delivery", "setpoint", "current_temp", "temp_recorder"):
                        payload[key] = ""
                elif payload["load_type"] == "" or data.get("vehicle_type") != "reefer":
                    for key in ("setpoint", "current_temp", "temp_recorder"):
                        payload[key] = ""
                prio_val = str(data.get("priority") or "normal").strip().lower() or "normal"
                if data.get("vehicle_type") not in ("truck", "trailer", "reefer") or prio_val not in (
                    "low",
                    "medium",
                    "high",
                    "critical",
                    "normal",
                ):
                    raise ValueError("Choose equipment and priority.")
                board_stage = str(data.get("board_stage") or "").strip()
                if not allowed_stage(board_stage):
                    raise ValueError("Choose a valid workflow stage.")
                requested_agent_id = str(data.get("agent_id") or "").strip()

                if requested_agent_id.lower() in ("", "unassigned", "none"):
                    payload.update({
                        "id": str(uuid.uuid4()),
                        "vehicle_type": data["vehicle_type"],
                        "priority": prio_val,
                        "board_stage": board_stage,
                        "unassigned": True,
                        "target_agent": None,
                    })
                else:
                    target = next(
                        (
                            u
                            for u in users()
                            if str(u["id"]) == requested_agent_id
                            and u.get("role") in ("agent", "super_admin", "developer", "manager", "admin")
                            and u.get("name")
                        ),
                        None,
                    )
                    if target is None:
                        raise ValueError("Choose a valid active agent for this case.")
                    if str(target["id"]) != str(actor["id"]) and actor["role"] not in ("developer", "super_admin"):
                        raise PermissionError("Only a manager can create cases for another agent.")
                    payload.update({
                        "id": str(uuid.uuid4()),
                        "vehicle_type": data["vehicle_type"],
                        "priority": prio_val,
                        "board_stage": board_stage,
                        "target_agent": {
                            "id": target["id"],
                            "name": target["name"],
                            "username": target.get("username", ""),
                        },
                    })
            else:
                action = data.get("action")
                if action == "undo_move":
                    token = text("undo_token", True, 64)
                    if not re.fullmatch(r"[0-9a-f]{64}", token):
                        raise ValueError("Invalid Undo token.")
                    case = undo_case(actor, case_id, token)
                    return jsonify({"ok": True, "case": serialize_case(case), "revision": workspace_revision(case)})
                if action not in (
                    "close",
                    "reopen",
                    "edit",
                    "note",
                    "note_edit",
                    "note_delete",
                    "note_pin",
                    "reassign",
                    "stage",
                    "move",
                    "rank",
                    "set_test",
                ):
                    raise ValueError("Choose a valid report action.")
                payload = {"action": action, "revision": text("revision", action not in ("rank", "set_test"), 64)}

                def _opt_rank():
                    raw_rank = data.get("board_rank")
                    if raw_rank is None:
                        return None
                    if isinstance(raw_rank, bool) or not isinstance(raw_rank, (int, float)):
                        raise ValueError("Choose a valid card position.")
                    rank_val = float(raw_rank)
                    if not (-1e12 <= rank_val <= 1e12):
                        raise ValueError("Choose a valid card position.")
                    return rank_val

                if action == "rank":
                    rank_val = _opt_rank()
                    if rank_val is None:
                        raise ValueError("Choose a valid card position.")
                    payload["board_rank"] = rank_val
                elif action == "set_test":
                    if str(actor.get("role") or "").lower() != "developer":
                        raise PermissionError("Only developers can mark or unmark test cases.")
                    if type(data.get("is_test")) is not bool:
                        raise ValueError("Choose whether to mark this case as a test.")
                    payload["is_test"] = data["is_test"]
                elif action in ("note", "note_edit", "note_delete", "note_pin"):
                    if action in ("note", "note_edit"):
                        payload["text"] = text("text", False, 4000)
                    if action == "note":
                        files = data.get("file_ids", [])
                        if (
                            not isinstance(files, list)
                            or len(files) > 12
                            or any(not isinstance(x, str) or not re.fullmatch(r"[0-9a-f]{32}", x) for x in files)
                        ):
                            raise ValueError("Choose valid conversation attachments.")
                        payload["file_ids"] = list(dict.fromkeys(files))
                        reply = data.get("reply_to_id", "")
                        if (
                            not isinstance(reply, str)
                            or len(reply) > 80
                            or (reply and not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", reply))
                        ):
                            raise ValueError("Choose a valid message to reply to.")
                        payload["reply_to_id"] = reply
                        if not payload["text"] and not payload["file_ids"]:
                            raise ValueError("Enter a message or attach a file.")
                    else:
                        note_id = data.get("note_id", "")
                        if note_id:
                            if not isinstance(note_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", note_id):
                                raise ValueError("Choose a valid comment.")
                            payload["note_id"] = note_id
                        else:
                            index = data.get("index")
                            if type(index) is not int or index < 0:
                                raise ValueError("Choose a valid comment.")
                            payload["index"] = index
                        if action == "note_pin":
                            if type(data.get("pinned")) is not bool:
                                raise ValueError("Choose a pin state.")
                            payload["pinned"] = data["pinned"]
                elif action == "reopen":
                    rank_val = _opt_rank()
                    if rank_val is not None:
                        payload["board_rank"] = rank_val
                    if data.get("allow_concurrent_move") is True:
                        payload["allow_concurrent_move"] = True
                    if data.get("unassign") is True:
                        payload["unassign"] = True
                    elif "agent_id" in data and str(data.get("agent_id") or "").strip():
                        target_id = str(data.get("agent_id") or "").strip()
                        if target_id.lower() in ("unassigned", "none", "0"):
                            payload["unassign"] = True
                        else:
                            target = resolve_active_agent(target_id)
                            if not target:
                                raise ValueError("Choose an active agent from the team.")
                            payload["target"] = {
                                "id": target["id"],
                                "name": target["name"],
                                "username": target.get("username", ""),
                            }
                    if "stage" in data and data.get("stage") is not None:
                        if not allowed_stage(data.get("stage")):
                            raise ValueError("Choose a valid workflow stage.")
                        payload["stage"] = str(data.get("stage") or "").strip()
                elif action in ("reassign", "move"):
                    target_id = str(data.get("agent_id") or "").strip()
                    target = next(
                        (
                            u
                            for u in users()
                            if str(u["id"]) == target_id
                            and u.get("role") in ("agent", "super_admin", "developer", "manager", "admin")
                        ),
                        None,
                    )
                    if not target:
                        raise ValueError("Choose an active agent from the team.")
                    payload["target"] = {
                        "id": target["id"],
                        "name": target["name"],
                        "username": target.get("username", ""),
                    }
                    if action == "move":
                        if not allowed_stage(data.get("stage")):
                            raise ValueError("Choose a valid workflow stage.")
                        payload["stage"] = str(data.get("stage") or "").strip()
                    rank_val = _opt_rank()
                    if rank_val is not None:
                        payload["board_rank"] = rank_val
                    if data.get("allow_concurrent_move") is True:
                        payload["allow_concurrent_move"] = True
                elif action == "stage":
                    if not allowed_stage(data.get("stage")):
                        raise ValueError("Choose a valid workflow stage.")
                    payload["stage"] = str(data.get("stage") or "").strip()
                    if data.get("unassign") is True:
                        payload["unassign"] = True
                    rank_val = _opt_rank()
                    if rank_val is not None:
                        payload["board_rank"] = rank_val
                    if data.get("allow_concurrent_move") is True:
                        payload["allow_concurrent_move"] = True
                elif action == "edit":
                    from backend.ai.fleet_expenses import expenses_shop_summary, expenses_total_str, normalize_expenses
                    fields = data.get("fields")
                    allowed = {
                        "card_color",
                        "priority",
                        "location",
                        "description",
                        "issue_text",
                        "shop_info",
                        "amount",
                        "expenses",
                        "report_driver",
                        "unit_number",
                        "unit_equipment",
                        "vehicle_type",
                        "comments",
                        "group_name",
                        "load_type",
                        "board_stage",
                        "pickup",
                        "delivery",
                        "part_number",
                        "issue_category",
                        "issue_category_source",
                        "setpoint",
                        "current_temp",
                        "temp_recorder",
                    }
                    if not isinstance(fields, dict) or not fields or set(fields) - allowed:
                        raise ValueError("Choose valid report fields.")
                    for key, value in fields.items():
                        if key == "expenses":
                            continue
                        if not isinstance(value, str) or len(value.strip()) > 4000:
                            raise ValueError("Check the report fields.")
                        if key in ("description", "issue_text") and not value.strip():
                            raise ValueError("The issue and description cannot be empty.")
                        if (
                            key in ("unit_number", "report_driver", "group_name", "part_number")
                            and len(value.strip()) > 200
                        ):
                            raise ValueError("The " + key.replace("_", " ") + " field is too long.")
                        if key == "shop_info" and len(value.strip()) > 1000:
                            raise ValueError("The shop info field is too long.")
                    if "card_color" in fields and not re.fullmatch(r"#[0-9a-f]{6}", fields["card_color"]):
                        raise ValueError("Choose a valid card color.")
                    if "priority" in fields and fields["priority"] not in ("low", "medium", "high", "critical", "normal"):
                        raise ValueError("Choose a valid priority.")
                    if "vehicle_type" in fields and fields["vehicle_type"] not in ("truck", "trailer", "reefer", ""):
                        raise ValueError("Choose valid equipment.")
                    if "amount" in fields:
                        raw = fields["amount"].strip()
                        if raw:
                            try:
                                amount = Decimal(raw)
                                if (
                                    not amount.is_finite()
                                    or amount < 0
                                    or amount > 10000000
                                    or amount.as_tuple().exponent < -2
                                ):
                                    raise ValueError("Amount must be between 0 and 10000000 with up to 2 decimals.")
                            except InvalidOperation:
                                raise ValueError("Enter a valid amount (for example, 125.50).")
                    normalized_expenses = None
                    if "expenses" in fields:
                        normalized_expenses = normalize_expenses(fields["expenses"], strict=True,
                            allowed_types=expense_options(case_id) if expense_options else None)
                    if "load_type" in fields and fields["load_type"] not in (
                        "",
                        "JBS Load",
                        "Meijer Load",
                        "Broker Load",
                        "OpenDeck",
                        "Empty",
                    ):
                        raise ValueError("Choose a valid load type.")
                    if "board_stage" in fields and not allowed_stage(fields["board_stage"]):
                        raise ValueError("Choose a valid workflow stage.")
                    if "temp_recorder" in fields and fields["temp_recorder"] not in ("", "Yes", "No"):
                        raise ValueError("Choose a valid temperature recorder value.")
                    clean_fields = {k: v.strip() for k, v in fields.items() if k != "expenses"}
                    if normalized_expenses is not None:
                        clean_fields["expenses"] = normalized_expenses
                        if normalized_expenses:
                            clean_fields["amount"] = expenses_total_str(normalized_expenses)
                            clean_fields["shop_info"] = expenses_shop_summary(normalized_expenses)
                        else:
                            if "amount" not in clean_fields:
                                clean_fields["amount"] = ""
                            if "shop_info" not in clean_fields:
                                clean_fields["shop_info"] = ""
                    payload["fields"] = clean_fields
                    if data.get("confirm_expense_clear") is True:
                        payload["confirm_expense_clear"] = True
                    base_fields = data.get("base_fields")
                    if isinstance(base_fields, dict):
                        clean_base = {}
                        for k, v in base_fields.items():
                            if k not in allowed:
                                continue
                            if k == "expenses":
                                if isinstance(v, list):
                                    clean_base["expenses"] = normalize_expenses(v, strict=False)
                            elif isinstance(v, (str, int, float)):
                                clean_base[k] = str(v).strip()
                        payload["base_fields"] = clean_base
                    if data.get("strict_base_fields") is True:
                        payload["strict_base_fields"] = True
            if case_id and payload.get("action") in ("move", "stage", "reassign") and data.get("request_undo") is True:
                payload["request_undo"] = True
            case = write_case(actor, payload, case_id)
            resp = {"ok": True, "case": serialize_case(case), "revision": workspace_revision(case)}
            if payload.get("action") == "edit":
                resp["edit_base_fields"] = workspace_edit_base(case)
                resp["field_version"] = (case.get("workspace_history") or [{}])[-1].get("field_version")
            record = case.get("_board_move_undo") if payload.get("request_undo") else None
            if isinstance(record, dict) and record.get("actor") == str(actor["id"]) and record.get("expires_at", 0) > time.time():
                resp["undo_token"] = record["token"]
                resp["undo_ttl_ms"] = max(0, int((record["expires_at"] - time.time()) * 1000))
            if payload.get("action") == "note" and isinstance(case.get("workspace_notes"), list) and case["workspace_notes"]:
                resp["note"] = normalize_notes([case["workspace_notes"][-1]])[0]
            return jsonify(resp)
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409 if case_id else 400
        except Exception:
            logger.exception("Workspace report write failed")
            return jsonify({"error": "The report could not be saved. Retry with your entered values."}), 503

    return api_workspace_write
