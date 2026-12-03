"""Board deletion, clearing and closure rules."""
from __future__ import annotations
import json
from backend.core.app_time import chicago_date_str
from backend.core.test_case_rules import TEST_LANE_STAGE
from backend.storage import db


def register_lifecycle(_storage_dir, _upsert_case_row, now_iso, _close_record, is_maintenance_report, workspace_revision, logger):
    def _is_active_live_board_case(case: dict) -> bool:
        return (
            isinstance(case, dict)
            and is_maintenance_report(case)
            and not case.get("board_hidden")
            and case.get("status") == "reported"
            and not case.get("closed_at")
            and (chicago_date_str(case.get("reported_at")) or "") >= "2026-10-12"
        )


    _PRIVILEGED_DELETE_ROLES = ("developer", "super_admin", "admin", "manager")
    _BOARD_DELETE_ROLES = (*_PRIVILEGED_DELETE_ROLES, "agent")


    def case_delete_permissions(case: dict | None, actor_or_role, *, has_cases_access: bool = True) -> tuple[bool, bool]:
        """Return `(can_delete_board, can_delete_permanent)` for an actor or role on a case."""
        if not has_cases_access:
            return (False, False)
        if isinstance(actor_or_role, dict):
            role = str(actor_or_role.get("role") or "").lower()
        else:
            role = str(actor_or_role or "").lower()
        is_test = bool((case or {}).get("is_test") or (case or {}).get("is_testing"))
        if is_test and role != "developer":
            return (False, False)
        return (role in _BOARD_DELETE_ROLES, role in _PRIVILEGED_DELETE_ROLES)


    def remove_live_board_case(actor: dict, case_id: str, *, mode: str, revision: str) -> dict:
        """Hide one card or delete its stored content, under the same writer lock.

        A content-free deletion event remains so connected boards receive a removal.
        Uploaded files are cleaned by the API after this transaction commits.
        """
        role = str((actor or {}).get("role") or "").lower()
        if mode not in ("board", "permanent"):
            raise ValueError("Choose board removal or permanent deletion.")
        can_board, can_permanent = case_delete_permissions(None, role)
        if mode == "permanent" and not can_permanent:
            raise PermissionError("Only managers and developers can permanently delete cases.")
        if mode == "board" and not can_board:
            raise PermissionError("You do not have permission to delete cases from the board.")
        from backend.storage.board_order import KEY as BOARD_ORDER_KEY

        now = now_iso()
        actor_id = str(actor.get("id") or "")
        actor_name = str(actor.get("name") or ("Agent" if role == "agent" else "Manager"))
        media_ids = []
        with db.write_tx(_storage_dir()) as conn:
            row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
            if not row:
                raise LookupError("Case not found. It may already have been deleted.")
            case = json.loads(row["data_json"])
            if not is_maintenance_report(case):
                raise ValueError("Only maintenance report cases can be deleted here.")
            can_board_case, can_perm_case = case_delete_permissions(case, role)
            if not (can_perm_case if mode == "permanent" else can_board_case):
                raise PermissionError("This test case is read-only for non-developers.")
            if not revision or revision != workspace_revision(case):
                raise ValueError("This report changed. Review it again before deleting.")
            conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (case_id,))
            if mode == "board":
                if case.get("status") != "done":
                    _close_record(case)
                    case.update({"closed_by_id": actor.get("id"), "closed_by_name": actor_name})
                case.update({"board_hidden": True, "board_hidden_at": now,
                             "board_hidden_by": actor_name, "updated_at": now})
                case.setdefault("workspace_history", []).append({
                    "action": "board_cleared", "author": actor_name, "author_id": actor_id,
                    "author_role": role, "scope": "single", "created_at": now,
                })
                _upsert_case_row(conn, case, event_type="board_cleared",
                                 actor_id=actor_id, actor_name=actor_name)
            else:
                deleted_snapshot = {
                    "case_id": case_id,
                    "unit_number": str(case.get("unit_number") or "").strip(),
                    "vehicle_type": str(case.get("vehicle_type") or "").strip(),
                    "driver_name": str(case.get("report_driver") or case.get("driver_name") or "").strip(),
                    "issue_text": str(case.get("report_issue") or case.get("description") or "").strip()[:260],
                    "shop_info": str(case.get("shop_info") or "").strip()[:140],
                    "amount": str(case.get("amount") or "").strip()[:48],
                    "priority": str(case.get("priority") or "normal").strip(),
                    "board_stage": str(case.get("board_stage") or "").strip(),
                    "status": str(case.get("status") or "").strip(),
                    "agent_name": str(case.get("agent_name") or "").strip(),
                    "is_test": bool(case.get("is_test") or case.get("is_testing")),
                    "actor_id": actor_id,
                    "actor_name": actor_name,
                    "actor_role": role,
                    "created_at": now,
                }
                for media in case.get("media") or []:
                    if isinstance(media, dict):
                        file_id = media.get("file_id") or media.get("id")
                    elif isinstance(media, (list, tuple)) and len(media) >= 2:
                        file_id = media[1]
                    else:
                        continue
                    if file_id:
                        media_ids.append(str(file_id))
                for table in ("case_notes", "case_attachments", "case_events", "workspace_presence"):
                    conn.execute(f"DELETE FROM {table} WHERE case_id=?", (case_id,))
                for notification in conn.execute("SELECT id, data_json FROM notifications").fetchall():
                    try:
                        data = json.loads(notification["data_json"])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(data, dict) and str(data.get("case_id") or "") == case_id:
                        conn.execute("DELETE FROM notifications WHERE id=?", (notification["id"],))
                for pref in conn.execute("SELECT user_id, data_json FROM preferences").fetchall():
                    try:
                        data = json.loads(pref["data_json"])
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(data, dict):
                        continue
                    before = json.dumps(data)
                    if isinstance(data.get("case_reads"), dict):
                        data["case_reads"].pop(case_id, None)
                    board = data.get("workspace_board")
                    if isinstance(board, dict) and isinstance(board.get("watchlist_ids"), list):
                        board["watchlist_ids"] = [cid for cid in board["watchlist_ids"] if str(cid) != case_id]
                    if json.dumps(data) != before:
                        conn.execute("UPDATE preferences SET data_json=?, updated_at=? WHERE user_id=?",
                                     (json.dumps(data, separators=(",", ":")), now, pref["user_id"]))
                conn.execute("DELETE FROM cases WHERE id=?", (case_id,))
                # Keep case_events deletion sync marker content-free; persist global audit summary separately.
                db.append_case_event(conn, case_id, "deleted", created_at=now)
                audit_row = conn.execute(
                    "SELECT version, data_json FROM kv_state WHERE key=?", ("workspace_deleted_records",)
                ).fetchone()
                audit_list = []
                audit_ver = 0
                if audit_row:
                    audit_ver = int(audit_row["version"] or 0)
                    try:
                        parsed_audit = json.loads(audit_row["data_json"])
                        if isinstance(parsed_audit, list):
                            audit_list = [r for r in parsed_audit if isinstance(r, dict) and str(r.get("case_id") or "") != case_id]
                    except (TypeError, ValueError):
                        audit_list = []
                audit_list.insert(0, deleted_snapshot)
                audit_list = audit_list[:400]
                conn.execute(
                    "INSERT INTO kv_state(key, version, data_json) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET version=excluded.version, data_json=excluded.data_json",
                    ("workspace_deleted_records", audit_ver + 1, json.dumps(audit_list, separators=(",", ":"))),
                )
                db.bump_version(conn, "cases_version")

            order = conn.execute("SELECT version, data_json FROM kv_state WHERE key=?", (BOARD_ORDER_KEY,)).fetchone()
            if order:
                groups = json.loads(order["data_json"])
                if isinstance(groups, dict):
                    groups = {k: [cid for cid in ids if str(cid) != case_id]
                              for k, ids in groups.items() if isinstance(ids, list)}
                    conn.execute("UPDATE kv_state SET version=?, data_json=? WHERE key=?",
                                 (int(order["version"]) + 1, json.dumps(groups, separators=(",", ":")), BOARD_ORDER_KEY))
        return {"deleted_id": case_id, "preserved_in_db": mode == "board", "mode": mode,
                "media_ids": media_ids}


    def clear_live_board_cases(actor: dict, *, scope: str = "active") -> dict:
        """Remove cards from Live Board while keeping every case record safely in the database."""
        role = str((actor or {}).get("role") or "").lower()
        if role != "developer":
            raise PermissionError("Only developers can clear the Live Board.")
        clean_scope = str(scope or "active").strip().lower()
        if clean_scope not in ("active", "active_and_done", "test_only"):
            raise ValueError("Choose a valid Live Board clear scope.")

        from backend.storage.board_order import KEY as BOARD_ORDER_KEY

        sdir = _storage_dir()
        deleted_ids: list[str] = []
        now = now_iso()
        actor_id = str(actor.get("id") or "")
        actor_name = str(actor.get("name") or "Manager").strip() or "Manager"

        with db.write_tx(sdir) as conn:
            rows = conn.execute(
                "SELECT id, status, closed_at, data_json FROM cases WHERE status IN ('reported', 'done')"
            ).fetchall()
            for row in rows:
                try:
                    c = json.loads(row["data_json"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(c, dict) or c.get("board_hidden"):
                    continue
                cid = str(c.get("id") or row["id"] or "").strip()
                if not cid or not is_maintenance_report(c):
                    continue
                is_active = _is_active_live_board_case(c)
                is_ws_done = c.get("status") == "done" and any(
                    isinstance(h, dict) and h.get("action") == "close"
                    for h in (c.get("workspace_history") or [])
                )
                is_test_card = (
                    str(c.get("board_stage") or "").strip().lower() == TEST_LANE_STAGE
                    or bool(c.get("is_test") or c.get("is_testing"))
                )
                if clean_scope == "active" and not is_active:
                    continue
                if clean_scope == "test_only" and not (is_active and is_test_card):
                    continue
                if clean_scope == "active_and_done" and not (is_active or is_ws_done):
                    continue

                if c.get("status") != "done":
                    _close_record(c)
                    c.setdefault("closed_by_id", actor.get("id"))
                    c.setdefault("closed_by_name", actor_name)
                c["board_hidden"] = True
                c["board_hidden_at"] = now
                c["board_hidden_by"] = actor_name
                c["updated_at"] = now
                c.setdefault("workspace_history", []).append({
                    "action": "board_cleared",
                    "author": actor_name,
                    "author_id": actor_id,
                    "scope": clean_scope,
                    "created_at": now,
                })
                _upsert_case_row(
                    conn,
                    c,
                    event_type="board_cleared",
                    actor_id=actor_id,
                    actor_name=actor_name,
                )
                deleted_ids.append(cid)

            if deleted_ids:
                for idx in range(0, len(deleted_ids), 250):
                    batch = deleted_ids[idx:idx + 250]
                    placeholders = ",".join("?" for _ in batch)
                    conn.execute(f"DELETE FROM active_alerts WHERE alert_id IN ({placeholders})", batch)

                order_row = conn.execute("SELECT version, data_json FROM kv_state WHERE key=?", (BOARD_ORDER_KEY,)).fetchone()
                if order_row:
                    try:
                        groups = json.loads(order_row["data_json"])
                    except (TypeError, ValueError):
                        groups = {}
                    if isinstance(groups, dict):
                        deleted_set = set(deleted_ids)
                        cleaned_groups = {
                            k: [x for x in v if x not in deleted_set]
                            for k, v in groups.items()
                            if isinstance(v, list)
                        }
                        conn.execute(
                            "UPDATE kv_state SET version=?, data_json=? WHERE key=?",
                            (int(order_row["version"]) + 1, json.dumps(cleaned_groups, separators=(",", ":")), BOARD_ORDER_KEY),
                        )
                db.bump_version(conn, "cases_version")

        logger.warning(
            "Live Board cards archived from board by %s (%s): scope=%s count=%d (cases preserved in SQLite)",
            actor_name,
            actor_id,
            clean_scope,
            len(deleted_ids),
        )
        return {
            "deleted_ids": deleted_ids,
            "deleted_count": len(deleted_ids),
            "preserved_in_db": True,
            "scope": clean_scope,
        }


    def close_all_live_board_cases(actor: dict, *, scope: str = "active") -> dict:
        """Close all active Live Board cards in a single transaction (Managers/Developers only)."""
        role = str((actor or {}).get("role") or "").lower()
        if role not in ("developer", "super_admin"):
            raise PermissionError("Only managers and developers can bulk-close the Live Board.")
        clean_scope = str(scope or "active").strip().lower()
        if clean_scope not in ("active", "test_only"):
            raise ValueError("Choose a valid close-all scope.")

        sdir = _storage_dir()
        is_dev = role == "developer"
        actor_id = str(actor.get("id") or "")
        actor_name = str(actor.get("name") or "Manager").strip() or "Manager"
        now = now_iso()
        closed_ids: list[str] = []
        skipped_count = 0

        with db.write_tx(sdir) as conn:
            rows = conn.execute(
                "SELECT id, data_json FROM cases WHERE status='reported' AND (closed_at IS NULL OR closed_at='')"
            ).fetchall()
            for row in rows:
                try:
                    c = json.loads(row["data_json"])
                except (TypeError, ValueError):
                    continue
                if not _is_active_live_board_case(c):
                    continue
                is_test_card = (
                    str(c.get("board_stage") or "").strip().lower() == TEST_LANE_STAGE
                    or bool(c.get("is_test") or c.get("is_testing"))
                )
                if clean_scope == "test_only" and not is_test_card:
                    continue
                if bool(c.get("is_test") or c.get("is_testing")) and not is_dev:
                    skipped_count += 1
                    continue
                cid = str(c.get("id") or row["id"] or "").strip()
                if not cid:
                    continue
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
                _upsert_case_row(
                    conn,
                    c,
                    event_type="close",
                    actor_id=actor_id,
                    actor_name=actor_name,
                )
                conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (cid,))
                closed_ids.append(cid)

        return {
            "closed_ids": closed_ids,
            "closed_count": len(closed_ids),
            "skipped_count": skipped_count,
            "scope": clean_scope,
        }

    return (_is_active_live_board_case, case_delete_permissions, remove_live_board_case, clear_live_board_cases, close_all_live_board_cases, _PRIVILEGED_DELETE_ROLES, _BOARD_DELETE_ROLES)
