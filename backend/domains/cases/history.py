"""Audit history reconstruction and filtering."""
from __future__ import annotations
import json
from datetime import timedelta
from typing import Optional
from backend.core.app_time import utc_now
from backend.storage import db


def register_history(_storage_dir):
    _GLOBAL_HISTORY_CATEGORY = {
        "create": "create",
        "bot_report": "create",
        "edit": "edit",
        "set_test": "edit",
        "reassign": "move",
        "stage": "move",
        "move": "move",
        "reopen": "move",
        "close": "close",
        "board_cleared": "delete",
        "deleted": "delete",
        "note": "note",
        "note_edit": "note",
        "note_delete": "note",
        "note_pin": "note",
        "attachment_added": "file",
        "attachment_removed": "file",
        "attachment_renamed": "file",
        "attachment_updated": "file",
        "attachment_version_added": "file",
        "proof_added": "file",
        "proof_removed": "file",
        "telegram_attachment_removed": "file",
    }


    def get_global_workspace_history(
        *,
        actor_filter: str = "all",
        action_filter: str = "all",
        days: Optional[int] = 30,
        query: str = "",
        include_test: bool = False,
        limit: int = 80,
        offset: int = 0,
    ) -> dict:
        """Return paginated global workspace audit events with actor/action/time/text filtering."""
        limit = max(1, min(int(limit or 80), 250))
        offset = max(0, int(offset or 0))
        actor_raw = str(actor_filter or "all").strip()
        action_raw = str(action_filter or "all").strip().lower()
        q_norm = str(query or "").strip().lower()
        cutoff_iso = ""
        if days and int(days) > 0:
            cutoff_iso = (utc_now() - timedelta(days=int(days))).isoformat()

        raw_events: list[dict] = []
        synthetic_actor_names = {"", "system", "team member", "deleted record (legacy)", "unknown"}
        with db.read_conn(_storage_dir()) as conn:
            user_rows = conn.execute("SELECT id, name, username, role FROM users").fetchall()
            users_by_id: dict[str, dict] = {}
            users_by_username: dict[str, str] = {}
            name_buckets: dict[str, list[str]] = {}
            for u in user_rows:
                uid = str(u["id"])
                uname = str(u["name"] or "").strip()
                uhandle = str(u["username"] or "").strip().lstrip("@").lower()
                users_by_id[uid] = {"id": uid, "name": uname or uid, "username": uhandle, "role": str(u["role"] or "agent")}
                if uname:
                    name_buckets.setdefault(uname.lower(), []).append(uid)
                if uhandle:
                    users_by_username[uhandle] = uid
            users_by_name: dict[str, str] = {k: ids[0] for k, ids in name_buckets.items() if len(ids) == 1}
            name_counts: dict[str, int] = {k: len(ids) for k, ids in name_buckets.items()}

            def _canonical_actor(raw_id: str, raw_name: str, raw_role: str = "") -> tuple[str, str, str, str]:
                rid = str(raw_id or "").strip()
                rname = str(raw_name or "").strip()
                rlow = rname.lower()
                rhandle = rlow.lstrip("@")
                uid = ""
                if rid and rid in users_by_id:
                    uid = rid
                elif rhandle and rhandle in users_by_username:
                    uid = users_by_username[rhandle]
                elif rlow and rlow in users_by_name:
                    uid = users_by_name[rlow]
                if uid and uid in users_by_id:
                    urec = users_by_id[uid]
                    cname = urec["name"]
                    crole = str(urec.get("role") or raw_role or "").strip().lower()
                    return uid, cname, crole, urec.get("username", "")
                return rid, rname, str(raw_role or "").strip().lower(), (rhandle if "@" in rname else "")

            case_rows = conn.execute("SELECT id, status, agent_id, unit_number, driver_name, data_json FROM cases").fetchall()
            present_case_ids: set[str] = set()
            for row in case_rows:
                cid = str(row["id"] or "")
                present_case_ids.add(cid)
                try:
                    c = json.loads(row["data_json"])
                except Exception:
                    continue
                if not isinstance(c, dict):
                    continue
                is_test = bool(c.get("is_test") or c.get("is_testing"))
                if is_test and not include_test:
                    continue
                hist = c.get("workspace_history") or []
                if not isinstance(hist, list):
                    continue
                unit = str(c.get("unit_number") or row["unit_number"] or "").strip()
                driver = str(c.get("report_driver") or c.get("driver_name") or row["driver_name"] or "").strip()
                c_status = str(c.get("status") or row["status"] or "")
                c_prio = str(c.get("priority") or "normal")
                for idx, h in enumerate(hist):
                    if not isinstance(h, dict):
                        continue
                    act = str(h.get("action") or "update").strip().lower()
                    created_at = str(h.get("created_at") or "").strip()
                    if cutoff_iso and created_at and created_at < cutoff_iso:
                        continue
                    raw_name = str(h.get("author") or h.get("author_name") or "").strip()
                    raw_id = str(h.get("author_id") or "").strip()
                    raw_role = str(h.get("author_role") or "").strip().lower()
                    author_id, author_name, author_role, author_username = _canonical_actor(raw_id, raw_name, raw_role)
                    author_name = author_name or "System"
                    cat = _GLOBAL_HISTORY_CATEGORY.get(act, "other")
                    raw_events.append({
                        "event_id": f"{cid}:{idx}:{created_at}:{act}",
                        "case_id": cid,
                        "unit_number": unit,
                        "driver_name": driver,
                        "case_status": c_status,
                        "priority": c_prio,
                        "case_exists": True,
                        "is_test": is_test,
                        "action": act,
                        "category": cat,
                        "actor_id": author_id,
                        "actor_name": author_name,
                        "actor_username": author_username,
                        "actor_role": author_role,
                        "created_at": created_at,
                        "fields": list(h.get("fields") or []),
                        "changes": list(h.get("changes") or []),
                        "from": str(h.get("from") or ""),
                        "to": str(h.get("to") or ""),
                        "preview": str(h.get("preview") or ""),
                        "file_name": str(h.get("file_name") or ""),
                        "file_count": int(h.get("file_count") or 0),
                        "version": h.get("version"),
                        "scope": str(h.get("scope") or ""),
                        "source": str(h.get("source") or ""),
                        "pinned": h.get("pinned"),
                        "is_test_val": h.get("is_test"),
                    })

            # Surface permanent deletion markers & deleted case audit records
            deleted_audit_by_cid: dict[str, dict] = {}
            audit_kv = conn.execute(
                "SELECT data_json FROM kv_state WHERE key=?", ("workspace_deleted_records",)
            ).fetchone()
            if audit_kv and audit_kv["data_json"]:
                try:
                    parsed_audit = json.loads(audit_kv["data_json"])
                    if isinstance(parsed_audit, list):
                        for rec in parsed_audit:
                            if isinstance(rec, dict) and rec.get("case_id"):
                                deleted_audit_by_cid[str(rec["case_id"])] = rec
                except (TypeError, ValueError):
                    deleted_audit_by_cid = {}

            del_rows = conn.execute(
                "SELECT id, case_id, actor_id, actor_name, created_at FROM case_events WHERE event_type='deleted' ORDER BY id DESC LIMIT 300"
            ).fetchall()
            seen_deleted_cids: set[str] = set()

            def _append_deleted_event(dcid: str, eid: str, created_at: str, row_actor_id: str, row_actor_name: str, rec: dict | None) -> None:
                rec = rec or {}
                del_is_test = bool(rec.get("is_test"))
                if del_is_test and not include_test:
                    return
                raw_id = str(rec.get("actor_id") or row_actor_id or "").strip()
                raw_name = str(rec.get("actor_name") or row_actor_name or "").strip()
                raw_role = str(rec.get("actor_role") or "").strip().lower()
                d_actor_id, d_actor_name, d_actor_role, d_actor_username = _canonical_actor(raw_id, raw_name, raw_role)
                d_unit = str(rec.get("unit_number") or "").strip()
                d_driver = str(rec.get("driver_name") or "").strip()
                d_issue = str(rec.get("issue_text") or "").strip()
                d_shop = str(rec.get("shop_info") or "").strip()
                d_amount = str(rec.get("amount") or "").strip()
                d_agent = str(rec.get("agent_name") or "").strip()
                d_stage = str(rec.get("board_stage") or "").strip()
                d_vehicle = str(rec.get("vehicle_type") or "").strip()
                d_prev_status = str(rec.get("status") or "").strip()
                d_prio = str(rec.get("priority") or "normal").strip() or "normal"
                snapshot = {
                    "unit_number": d_unit,
                    "vehicle_type": d_vehicle,
                    "driver_name": d_driver,
                    "issue_text": d_issue,
                    "shop_info": d_shop,
                    "amount": d_amount,
                    "agent_name": d_agent,
                    "board_stage": d_stage,
                    "status": d_prev_status,
                    "priority": d_prio,
                } if any((d_unit, d_driver, d_issue, d_shop, d_amount, d_agent, d_stage)) else None
                raw_events.append({
                    "event_id": eid,
                    "case_id": dcid,
                    "unit_number": d_unit,
                    "driver_name": d_driver,
                    "case_status": "deleted",
                    "priority": d_prio,
                    "case_exists": False,
                    "is_test": del_is_test,
                    "action": "deleted",
                    "category": "delete",
                    "actor_id": d_actor_id,
                    "actor_name": d_actor_name or "Deleted Record (Legacy)",
                    "actor_username": d_actor_username,
                    "actor_role": d_actor_role,
                    "created_at": created_at,
                    "fields": [],
                    "changes": [],
                    "from": "",
                    "to": "",
                    "preview": d_issue[:160],
                    "file_name": "",
                    "file_count": 0,
                    "version": None,
                    "scope": "permanent",
                    "source": "workspace",
                    "pinned": None,
                    "is_test_val": None,
                    "deleted_snapshot": snapshot,
                })

            for dr in del_rows:
                dcid = str(dr["case_id"] or "")
                if not dcid or dcid in present_case_ids:
                    continue
                seen_deleted_cids.add(dcid)
                rec = deleted_audit_by_cid.get(dcid)
                created_at = str((rec or {}).get("created_at") or dr["created_at"] or "").strip()
                if cutoff_iso and created_at and created_at < cutoff_iso:
                    continue
                _append_deleted_event(
                    dcid,
                    f"del:{dr['id']}:{dcid}",
                    created_at,
                    str(dr["actor_id"] or ""),
                    str(dr["actor_name"] or ""),
                    rec,
                )
            for dcid, rec in deleted_audit_by_cid.items():
                if dcid in present_case_ids or dcid in seen_deleted_cids:
                    continue
                created_at = str(rec.get("created_at") or "").strip()
                if cutoff_iso and created_at and created_at < cutoff_iso:
                    continue
                _append_deleted_event(dcid, f"delrec:{dcid}", created_at, "", "", rec)

        # Distinct canonical team actors across the time window (merge IDs/names cleanly and omit synthetic placeholders)
        actor_counts: dict[str, dict] = {}
        for ev in raw_events:
            aname = str(ev.get("actor_name") or "").strip()
            aname_low = aname.lower()
            aid = str(ev.get("actor_id") or "").strip()
            if aname_low in synthetic_actor_names:
                continue
            if aid and aid in users_by_id:
                canon_key = aid
            else:
                canon_key = f"name:{aname_low}"
            if canon_key not in actor_counts:
                actor_counts[canon_key] = {
                    "key": aid or f"name:{aname_low}",
                    "id": aid,
                    "name": aname,
                    "username": ev.get("actor_username") or "",
                    "role": ev.get("actor_role") or "",
                    "count": 0,
                }
            else:
                existing = actor_counts[canon_key]
                if aid and aid in users_by_id:
                    existing["id"] = aid
                    existing["key"] = aid
                if not existing.get("username") and ev.get("actor_username"):
                    existing["username"] = ev.get("actor_username") or ""
                if not existing.get("role") and ev.get("actor_role"):
                    existing["role"] = ev.get("actor_role") or ""
            actor_counts[canon_key]["count"] += 1

        # Filter by actor strictly by canonical user ID when known; never merge two users sharing a display name
        if actor_raw and actor_raw.lower() != "all":
            actor_lower = actor_raw.lower()
            actor_handle = actor_lower.lstrip("@")
            if actor_raw in users_by_id:
                target_rec = users_by_id[actor_raw]
                target_name = target_rec["name"].strip().lower()
                target_handle = target_rec["username"]
                allow_name_fallback = name_counts.get(target_name, 0) == 1
                scoped_by_actor = [
                    ev for ev in raw_events
                    if ev["actor_id"] == actor_raw
                    or (
                        (not ev["actor_id"] or ev["actor_id"] not in users_by_id)
                        and (
                            (target_handle and (ev.get("actor_username") or "").lower() == target_handle)
                            or (allow_name_fallback and target_name and ev["actor_name"].strip().lower() == target_name)
                        )
                    )
                ]
            elif actor_lower.startswith("name:"):
                target_name = actor_lower[5:].strip()
                scoped_by_actor = [
                    ev for ev in raw_events
                    if (not ev["actor_id"] or ev["actor_id"] not in users_by_id)
                    and ev["actor_name"].strip().lower() == target_name
                ]
            else:
                scoped_by_actor = [
                    ev for ev in raw_events
                    if (ev["actor_id"] and ev["actor_id"] == actor_raw)
                    or (actor_handle and (ev.get("actor_username") or "").lower() == actor_handle)
                    or (
                        (not ev["actor_id"] or ev["actor_id"] not in users_by_id)
                        and ev["actor_name"].strip().lower() == actor_lower
                    )
                ]
        else:
            scoped_by_actor = raw_events

        summary = {
            "total": len(scoped_by_actor),
            "create": sum(1 for ev in scoped_by_actor if ev["category"] == "create"),
            "edit": sum(1 for ev in scoped_by_actor if ev["category"] == "edit"),
            "move": sum(1 for ev in scoped_by_actor if ev["category"] == "move"),
            "close": sum(1 for ev in scoped_by_actor if ev["category"] == "close"),
            "delete": sum(1 for ev in scoped_by_actor if ev["category"] == "delete"),
            "note_file": sum(1 for ev in scoped_by_actor if ev["category"] in ("note", "file")),
        }

        # Filter by action/category and free-text query
        filtered: list[dict] = []
        for ev in scoped_by_actor:
            if action_raw and action_raw != "all":
                if action_raw == "note_file":
                    if ev["category"] not in ("note", "file"):
                        continue
                elif action_raw in ("create", "edit", "move", "close", "delete", "note", "file"):
                    if ev["category"] != action_raw and ev["action"] != action_raw:
                        continue
                elif ev["action"] != action_raw:
                    continue
            if q_norm:
                change_parts = " ".join(
                    f"{ch.get('field', '')} {ch.get('from', '')} {ch.get('to', '')}"
                    for ch in (ev.get("changes") or []) if isinstance(ch, dict)
                )
                snap = ev.get("deleted_snapshot") or {}
                hay = " ".join([
                    ev["case_id"],
                    ev["unit_number"],
                    ev["driver_name"],
                    ev["actor_name"],
                    ev.get("actor_role") or "",
                    ev["action"],
                    ev["category"],
                    " ".join(str(f) for f in (ev.get("fields") or [])),
                    change_parts,
                    ev["from"],
                    ev["to"],
                    ev["preview"],
                    ev["file_name"],
                    ev["scope"],
                    str(snap.get("issue_text") or ""),
                    str(snap.get("shop_info") or ""),
                    str(snap.get("amount") or ""),
                    str(snap.get("agent_name") or ""),
                    str(snap.get("vehicle_type") or ""),
                ]).lower()
                if q_norm not in hay:
                    continue
            filtered.append(ev)

        filtered.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        total = len(filtered)
        page_items = filtered[offset:offset + limit]
        return {
            "events": page_items,
            "total": total,
            "has_more": (offset + len(page_items)) < total,
            "summary": summary,
            "actors": sorted(actor_counts.values(), key=lambda a: (-a["count"], a["name"].lower())),
        }

    return (get_global_workspace_history, _GLOBAL_HISTORY_CATEGORY)
