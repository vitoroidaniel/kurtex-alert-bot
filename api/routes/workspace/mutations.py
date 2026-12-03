"""Live Board mutations: explicit request and domain dependencies."""
from __future__ import annotations
import hashlib
import json
import re
import shutil
import uuid
from decimal import Decimal
from decimal import InvalidOperation
from flask import jsonify
from flask import request
from backend.storage import case_store


def register_mutations(*,
    app,
    logger,
    serialize_case,
    _normalize_case_notes,
    fleet_knowledge,
    get_all_user_dicts,
    infer_issue_category,
    read_issue_categories,
    remove_live_board_case,
    workspace_revision,
    workspace_write,
    _data_dir,
    _workspace_actor,
    _is_allowed_stage,
    _resolve_active_agent,
    _ALLOWED_PRIORITIES,
):
    @app.route("/api/workspace/cases", methods=["POST"])
    @app.route("/api/workspace/cases/<case_id>", methods=["PATCH"])
    def api_workspace_write(case_id=None):
        actor, error = _workspace_actor()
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
                        read_issue_categories(_data_dir()),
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
                if not _is_allowed_stage(board_stage):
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
                            for u in get_all_user_dicts()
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
                operation_id = data.get("operation_id")
                if operation_id is not None:
                    if action not in ("close", "reopen", "move", "stage", "rank", "reassign") or (
                        not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                    ):
                        raise ValueError("Invalid board operation ID.")
                    payload["operation_id"] = operation_id
                    payload["operation_fingerprint"] = hashlib.sha256(
                        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()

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
                            target = _resolve_active_agent(target_id)
                            if not target:
                                raise ValueError("Choose an active agent from the team.")
                            payload["target"] = {
                                "id": target["id"],
                                "name": target["name"],
                                "username": target.get("username", ""),
                            }
                    if "stage" in data and data.get("stage") is not None:
                        if not _is_allowed_stage(data.get("stage")):
                            raise ValueError("Choose a valid workflow stage.")
                        payload["stage"] = str(data.get("stage") or "").strip()
                elif action in ("reassign", "move"):
                    target_id = str(data.get("agent_id") or "").strip()
                    target = next(
                        (
                            u
                            for u in get_all_user_dicts()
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
                        if not _is_allowed_stage(data.get("stage")):
                            raise ValueError("Choose a valid workflow stage.")
                        payload["stage"] = str(data.get("stage") or "").strip()
                    rank_val = _opt_rank()
                    if rank_val is not None:
                        payload["board_rank"] = rank_val
                    if data.get("allow_concurrent_move") is True:
                        payload["allow_concurrent_move"] = True
                elif action == "stage":
                    if not _is_allowed_stage(data.get("stage")):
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
                    fields = data.get("fields")
                    allowed = {
                        "card_color",
                        "priority",
                        "location",
                        "description",
                        "issue_text",
                        "shop_info",
                        "amount",
                        "report_driver",
                        "unit_number",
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
                    if "load_type" in fields and fields["load_type"] not in (
                        "",
                        "JBS Load",
                        "Meijer Load",
                        "Broker Load",
                        "OpenDeck",
                        "Empty",
                    ):
                        raise ValueError("Choose a valid load type.")
                    if "board_stage" in fields and not _is_allowed_stage(fields["board_stage"]):
                        raise ValueError("Choose a valid workflow stage.")
                    if "temp_recorder" in fields and fields["temp_recorder"] not in ("", "Yes", "No"):
                        raise ValueError("Choose a valid temperature recorder value.")
                    payload["fields"] = {k: v.strip() for k, v in fields.items()}
                    base_fields = data.get("base_fields")
                    if isinstance(base_fields, dict):
                        payload["base_fields"] = {
                            k: str(v).strip()
                            for k, v in base_fields.items()
                            if k in allowed and isinstance(v, (str, int, float))
                        }
            case = workspace_write(actor, payload, case_id)
            resp = {"ok": True, "case": serialize_case(case), "revision": workspace_revision(case)}
            if payload.get("action") == "note" and isinstance(case.get("workspace_notes"), list) and case["workspace_notes"]:
                resp["note"] = _normalize_case_notes([case["workspace_notes"][-1]])[0]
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

    @app.route("/api/workspace/cases/<case_id>", methods=["DELETE"])
    def api_workspace_delete_case(case_id):
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("confirm") is not True:
            return jsonify({"error": "Confirm the case deletion first."}), 400
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", case_id):
            return jsonify({"error": "Invalid case ID."}), 400
        mode = data.get("mode")
        if mode not in ("board", "permanent") or not isinstance(data.get("revision"), str):
            return jsonify({"error": "Choose a deletion option and reload the case."}), 400
        # Resolve and verify the exact file target before any database mutation.
        uploads = (_data_dir() / "workspace_uploads").resolve()
        folder = uploads / case_id
        if not uploads.is_relative_to(_data_dir().resolve()) or folder.is_symlink() or folder.resolve().parent != uploads:
            return jsonify({"error": "Case upload path is invalid."}), 400
        try:
            result = remove_live_board_case(actor, case_id, mode=mode, revision=data["revision"])
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        except Exception:
            logger.exception("Case deletion failed")
            return jsonify({"error": "The case could not be deleted. Please retry."}), 503
        media_ids = result.pop("media_ids", [])
        cleanup_pending = False
        if mode == "permanent":
            try:
                fleet_knowledge().delete_case(case_id)
                if folder.exists():
                    shutil.rmtree(folder)
                cache = _data_dir() / "telegram_media_cache"
                for file_id in media_ids:
                    digest = hashlib.sha256(file_id.encode()).hexdigest()
                    for ext in (".bin", ".json"):
                        (cache / (digest + ext)).unlink(missing_ok=True)
            except Exception:
                cleanup_pending = True
                logger.exception("Case deleted from database; attachment or search-index cleanup pending for %s", case_id)
        return jsonify({"ok": True, **result, "file_cleanup_pending": cleanup_pending})


    @app.route("/api/workspace/cases/bulk", methods=["POST"])
    def api_workspace_cases_bulk():
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid bulk update payload."}), 400
        raw_ids = data.get("case_ids")
        if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 100:
            return jsonify({"error": "Select between 1 and 100 cases."}), 400
        case_ids = list(dict.fromkeys(str(cid).strip() for cid in raw_ids if str(cid or "").strip()))
        if not case_ids:
            return jsonify({"error": "Select at least one valid case."}), 400

        action = str(data.get("action") or "update").strip().lower()
        if action not in ("update", "close", "reopen"):
            return jsonify({"error": "Choose a valid bulk action."}), 400

        target = None
        has_agent = "agent_id" in data and str(data.get("agent_id") or "").strip() != ""
        has_stage = "board_stage" in data and data.get("board_stage") is not None
        has_priority = "priority" in data and str(data.get("priority") or "").strip() != ""

        if action == "update":
            if not (has_agent or has_stage or has_priority):
                return jsonify({"error": "Choose an agent, workflow stage, or priority to apply."}), 400
            if has_agent:
                target = _resolve_active_agent(str(data.get("agent_id") or ""))
                if not target:
                    return jsonify({"error": "Choose an active agent from the team."}), 400
                target_dict = {
                    "id": target["id"],
                    "name": target["name"],
                    "username": target.get("username", ""),
                }
            else:
                target_dict = None
            stage_val = None
            if has_stage:
                stage_val = str(data.get("board_stage") or "").strip()
                if not _is_allowed_stage(stage_val):
                    return jsonify({"error": "Choose a valid workflow stage."}), 400
            prio_val = None
            if has_priority:
                prio_val = str(data.get("priority") or "").strip().lower()
                if prio_val not in _ALLOWED_PRIORITIES:
                    return jsonify({"error": "Choose a valid priority."}), 400

        updated_ids = []
        skipped = []
        for cid in case_ids:
            raw_case = case_store.get_case(cid)
            if not raw_case:
                skipped.append({"id": cid, "reason": "Case not found."})
                continue
            try:
                cur = raw_case
                if action == "close":
                    workspace_write(
                        actor,
                        {"action": "close", "revision": workspace_revision(cur)},
                        cid,
                    )
                elif action == "reopen":
                    workspace_write(
                        actor,
                        {"action": "reopen", "revision": workspace_revision(cur)},
                        cid,
                    )
                else:
                    if prio_val is not None and str(cur.get("priority") or "normal") != prio_val:
                        cur = workspace_write(
                            actor,
                            {
                                "action": "edit",
                                "revision": workspace_revision(cur),
                                "fields": {"priority": prio_val},
                                "base_fields": {"priority": str(cur.get("priority") or "")},
                            },
                            cid,
                        )
                    if target_dict is not None and stage_val is not None:
                        workspace_write(
                            actor,
                            {
                                "action": "move",
                                "revision": workspace_revision(cur),
                                "target": target_dict,
                                "stage": stage_val,
                                "allow_concurrent_move": True,
                            },
                            cid,
                        )
                    elif target_dict is not None:
                        workspace_write(
                            actor,
                            {
                                "action": "reassign",
                                "revision": workspace_revision(cur),
                                "target": target_dict,
                                "allow_concurrent_move": True,
                            },
                            cid,
                        )
                    elif stage_val is not None:
                        workspace_write(
                            actor,
                            {
                                "action": "stage",
                                "revision": workspace_revision(cur),
                                "stage": stage_val,
                                "allow_concurrent_move": True,
                            },
                            cid,
                        )
                updated_ids.append(cid)
            except (PermissionError, LookupError, ValueError) as exc:
                skipped.append({"id": cid, "reason": str(exc)})
            except Exception:
                logger.exception("Bulk update failed for %s", cid)
                skipped.append({"id": cid, "reason": "Unexpected save error."})

        return jsonify({
            "ok": True,
            "updated_ids": updated_ids,
            "updated_count": len(updated_ids),
            "skipped": skipped,
        })

    return (
        api_workspace_write,
        api_workspace_delete_case,
        api_workspace_cases_bulk,
    )
