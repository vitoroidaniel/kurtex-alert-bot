"""Account-name synchronization and bulk case changes."""
from __future__ import annotations
import json
from backend.storage import db


def register_account_changes(_storage_dir, _upsert_case_row, now_iso, _close_record, is_maintenance_report, _is_active_live_board_case):
    def sync_user_display_on_cases(user_id: int, name: str, username: str) -> int:
        """Propagate a user's updated display name/@username across active cases and notes."""
        sdir = _storage_dir()
        clean_name = str(name or "").strip()
        clean_uname = str(username or "").strip().lstrip("@")
        uid_str = str(user_id)
        updated = 0
        now = now_iso()
        with db.write_tx(sdir) as conn:
            rows = conn.execute("SELECT id, data_json FROM cases").fetchall()
            for r in rows:
                try:
                    c = json.loads(r["data_json"])
                except Exception:
                    continue
                if not isinstance(c, dict):
                    continue
                changed = False
                if str(c.get("agent_id") or "") == uid_str and c.get("status") in ("open", "assigned", "reported"):
                    if c.get("agent_name") != clean_name or c.get("agent_username", "") != clean_uname:
                        c["agent_name"] = clean_name
                        c["agent_username"] = clean_uname
                        changed = True
                if clean_name:
                    for note in (c.get("workspace_notes") or []):
                        if isinstance(note, dict) and str(note.get("author_id") or "").strip() == uid_str:
                            if note.get("author") != clean_name:
                                note["author"] = clean_name
                                changed = True
                if not changed:
                    continue
                c["updated_at"] = now
                _upsert_case_row(conn, c, event_type="updated", actor_id=uid_str, actor_name=clean_name)
                updated += 1
            if clean_name:
                try:
                    conn.execute(
                        "UPDATE case_notes SET author_name=? WHERE author_id=?",
                        (clean_name, uid_str),
                    )
                except Exception:
                    pass
        return updated


    def bulk_update_user_cases(actor: dict, target_user_id: int, payload: dict) -> dict:
        """Batch-edit a specific user's Live Board cases (Managers/Developers only)."""
        role = str((actor or {}).get("role") or "").lower()
        if role not in ("developer", "super_admin", "admin", "manager"):
            raise PermissionError("Only managers and developers can edit user case batches.")
        if not isinstance(payload, dict):
            raise ValueError("Invalid update payload.")

        from backend.storage.board_order import allowed_stages
        from backend.storage.user_store import get_user

        sdir = _storage_dir()
        is_dev = role == "developer"
        actor_id = str(actor.get("id") or "")
        actor_name = str(actor.get("name") or "Manager").strip() or "Manager"
        now = now_iso()

        case_ids_filter = payload.get("case_ids")
        selected_set = (
            {str(x).strip() for x in case_ids_filter if str(x or "").strip()}
            if isinstance(case_ids_filter, list) and case_ids_filter
            else None
        )

        bulk_action = str(payload.get("bulk_action") or "").strip().lower()
        if bulk_action not in ("", "close", "reopen", "clear_from_board"):
            raise ValueError("Choose a valid bulk action.")

        has_reassign = "reassign_to_id" in payload and str(payload.get("reassign_to_id") or "").strip() != ""
        target_assignee = None
        unassign = False
        if has_reassign:
            raw_target = str(payload.get("reassign_to_id") or "").strip()
            if raw_target == "unassigned":
                unassign = True
            else:
                if not raw_target.isdecimal():
                    raise ValueError("Choose a valid teammate to reassign cases to.")
                target_assignee = get_user(int(raw_target))
                if not target_assignee:
                    raise ValueError("Target agent account not found.")

        has_stage = "board_stage" in payload and payload.get("board_stage") is not None
        stage_val = None
        if has_stage:
            stage_val = str(payload.get("board_stage") or "").strip()
            if stage_val not in allowed_stages(sdir):
                raise ValueError("Choose a valid workflow stage.")

        has_prio = "priority" in payload and str(payload.get("priority") or "").strip() != ""
        prio_val = None
        if has_prio:
            prio_val = str(payload.get("priority") or "").strip().lower()
            if prio_val not in ("low", "medium", "high", "normal"):
                raise ValueError("Choose a valid priority.")

        has_shop = "shop_info" in payload and payload.get("shop_info") is not None
        shop_val = str(payload.get("shop_info") or "").strip()[:320] if has_shop else None

        if not any([bulk_action, has_reassign, has_stage, has_prio, has_shop]):
            raise ValueError("Choose at least one field or action to apply.")

        updated_ids: list[str] = []
        skipped_count = 0

        with db.write_tx(sdir) as conn:
            rows = conn.execute(
                "SELECT id, data_json FROM cases WHERE agent_id=? AND status IN ('reported', 'done')",
                (int(target_user_id),),
            ).fetchall()
            for row in rows:
                try:
                    c = json.loads(row["data_json"])
                except Exception:
                    continue
                if not isinstance(c, dict) or not is_maintenance_report(c):
                    continue
                cid = str(c.get("id") or row["id"] or "").strip()
                if selected_set is not None and cid not in selected_set:
                    continue
                is_active = _is_active_live_board_case(c)
                is_ws_done = c.get("status") == "done" and not c.get("board_hidden") and any(
                    isinstance(h, dict) and h.get("action") == "close"
                    for h in (c.get("workspace_history") or [])
                )
                if bulk_action == "reopen":
                    if c.get("status") != "done" and not c.get("board_hidden"):
                        continue
                elif not is_active and not (bulk_action == "clear_from_board" and is_ws_done):
                    continue

                if bool(c.get("is_test") or c.get("is_testing")) and not is_dev:
                    skipped_count += 1
                    continue

                if bulk_action == "reopen":
                    c.update({
                        "status": "reported",
                        "reported_at": c.get("reported_at") or now,
                        "closed_at": None,
                        "closed_by_id": None,
                        "closed_by_name": None,
                        "resolution_secs": None,
                        "board_hidden": False,
                        "reopened_at": now,
                        "reopened_by_id": actor.get("id"),
                        "reopened_by_name": actor_name,
                    })
                    c.pop("board_hidden_at", None)
                    c.pop("board_hidden_by", None)

                if unassign:
                    c["agent_id"] = None
                    c["agent_name"] = "Unassigned"
                    c["agent_username"] = ""
                elif target_assignee is not None:
                    c["agent_id"] = int(payload["reassign_to_id"])
                    c["agent_name"] = str(target_assignee.get("name") or "")
                    c["agent_username"] = str(target_assignee.get("username") or "").lstrip("@")

                if has_stage:
                    c["board_stage"] = stage_val
                if has_prio:
                    c["priority"] = prio_val
                if has_shop:
                    c["shop_info"] = shop_val

                if bulk_action == "close" and c.get("status") != "done":
                    _close_record(c)
                    c["closed_by_id"] = actor.get("id")
                    c["closed_by_name"] = actor_name
                    c.setdefault("workspace_history", []).append({
                        "action": "close",
                        "author": actor_name,
                        "author_id": actor_id,
                        "created_at": now,
                        "fields": [],
                    })
                    conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (cid,))
                elif bulk_action == "clear_from_board":
                    if c.get("status") != "done":
                        _close_record(c)
                        c.setdefault("closed_by_id", actor.get("id"))
                        c.setdefault("closed_by_name", actor_name)
                    c["board_hidden"] = True
                    c["board_hidden_at"] = now
                    c["board_hidden_by"] = actor_name
                    conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (cid,))

                c["updated_at"] = now
                c.setdefault("workspace_history", []).append({
                    "action": "user_bulk_edit",
                    "author": actor_name,
                    "author_id": actor_id,
                    "created_at": now,
                    "bulk_action": bulk_action or "edit",
                })
                _upsert_case_row(conn, c, event_type=bulk_action or "updated", actor_id=actor_id, actor_name=actor_name)
                updated_ids.append(cid)

        return {"updated_ids": updated_ids, "updated_count": len(updated_ids), "skipped_count": skipped_count}

    return (sync_user_display_on_cases, bulk_update_user_cases)
