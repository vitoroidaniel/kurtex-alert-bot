"""Manager & Developer Team Schedule REST routes (zero punch/attendance controls)."""
from __future__ import annotations

import re
from datetime import date, timedelta

from flask import jsonify, request

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
MAX_QUERY_SPAN_DAYS = 120
LEAVE_KINDS = frozenset({"holiday", "day_off", "sick"})
WORK_KINDS = frozenset({"morning", "day", "night", "custom"})
ROSTER_ROLES = frozenset({"agent", "super_admin", "manager", "admin", "administrator", "owner", "developer"})


def _default_roster_loader() -> list[dict]:
    from backend.storage import user_store

    return list(user_store.get_all_user_dicts())


def _month_bounds(month_raw: str, fallback: date) -> tuple[str, date, date]:
    match = MONTH_RE.match(month_raw)
    if match:
        yr, mo = int(match.group(1)), int(match.group(2))
        if 1970 <= yr <= 2100 and 1 <= mo <= 12:
            first_day = date(yr, mo, 1)
            next_month = date(yr + 1, 1, 1) if mo == 12 else date(yr, mo + 1, 1)
            return f"{yr:04d}-{mo:02d}", first_day, next_month - timedelta(days=1)
    first_day = date(fallback.year, fallback.month, 1)
    next_month = date(fallback.year + 1, 1, 1) if fallback.month == 12 else date(fallback.year, fallback.month + 1, 1)
    return fallback.strftime("%Y-%m"), first_day, next_month - timedelta(days=1)


def register(app, _team_schedule_actor, chicago_now, roster_loader=None):
    load_roster = roster_loader or _default_roster_loader

    @app.route("/api/team-schedule", methods=["GET"])
    def api_team_schedule_overview():
        actor, err = _team_schedule_actor(write=False)
        if err:
            return err

        from backend.storage import team_schedule_store as store

        today = chicago_now().date()
        today_str = today.isoformat()
        month_raw = str(request.args.get("month") or "").strip()
        month_str, first_day, last_day = _month_bounds(month_raw, today)

        padded_start = first_day - timedelta(days=7)
        padded_end = last_day + timedelta(days=7)

        start_param = str(request.args.get("start") or "").strip()
        end_param = str(request.args.get("end") or "").strip()
        if start_param or end_param:
            d1 = store.parse_ymd(start_param)
            d2 = store.parse_ymd(end_param)
            if not d1 or not d2:
                return jsonify({"error": "Invalid start or end date (expected YYYY-MM-DD)."}), 400
            if d2 < d1:
                return jsonify({"error": "end must be on or after start."}), 400
            if (d2 - d1).days + 1 > MAX_QUERY_SPAN_DAYS:
                return jsonify({"error": f"Date range cannot exceed {MAX_QUERY_SPAN_DAYS} days."}), 400
            range_start = min(padded_start, d1).isoformat() if month_raw else d1.isoformat()
            range_end = max(padded_end, d2).isoformat() if month_raw else d2.isoformat()
        else:
            range_start = padded_start.isoformat()
            range_end = padded_end.isoformat()

        blocks = store.list_blocks(range_start, range_end)
        today_blocks = (
            [b for b in blocks if b["start_date"] <= today_str <= b["end_date"]]
            if range_start <= today_str <= range_end
            else store.list_blocks(today_str, today_str)
        )

        roster: dict[str, dict] = {}
        for u in load_roster():
            role = str(u.get("role") or "agent").strip().lower()
            if role not in ROSTER_ROLES:
                continue
            uid = str(u.get("id") or "").strip()
            name = str(u.get("name") or u.get("username") or "").strip()
            if uid and name:
                roster[uid] = {"id": uid, "name": name, "role": role}

        actor_id = str(actor.get("id") or "").strip()
        actor_name = str(actor.get("name") or "").strip()
        if actor_id and actor_name:
            roster.setdefault(actor_id, {"id": actor_id, "name": actor_name, "role": actor.get("role", "super_admin")})

        for b in blocks:
            b_uid = str(b.get("user_id") or "").strip()
            b_name = str(b.get("user_name") or "").strip()
            if b_uid and b_name:
                roster.setdefault(b_uid, {"id": b_uid, "name": b_name, "role": "agent"})

        sorted_roster = sorted(roster.items(), key=lambda kv: (kv[1]["name"].casefold(), kv[0]))
        colors_map = store.resolve_member_colors_batch([(uid, info["name"]) for uid, info in sorted_roster])
        rates_map = store.list_member_rates()
        payroll_settings = store.get_payroll_settings()
        adjustments = store.list_payroll_adjustments(range_start, range_end)
        members_out = [
            {
                "id": uid,
                "name": info["name"],
                "role": info["role"],
                "color": colors_map[uid],
            }
            for uid, info in sorted_roster
        ]

        scheduled_today = len({b["user_id"] for b in today_blocks if b["shift_kind"] in WORK_KINDS})
        off_today = len({b["user_id"] for b in today_blocks if b["shift_kind"] in LEAVE_KINDS})

        resp = jsonify({
            "month": month_str,
            "today": today_str,
            "range_start": range_start,
            "range_end": range_end,
            "members": members_out,
            "blocks": blocks,
            "rates": rates_map,
            "payroll_settings": payroll_settings,
            "adjustments": adjustments,
            "summary": {
                "scheduled_today": scheduled_today,
                "off_today": off_today,
                "total_blocks": len(blocks),
            },
        })
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/team-schedule/blocks", methods=["POST"])
    def api_team_schedule_create_block():
        actor, err = _team_schedule_actor(write=True)
        if err:
            return err
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid schedule block payload."}), 400
        from backend.storage import team_schedule_store as store

        try:
            block = store.create_block(body, actor_name=actor.get("name", ""))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "block": block}), 201

    @app.route("/api/team-schedule/blocks/<block_id>", methods=["PUT", "DELETE"])
    def api_team_schedule_modify_block(block_id):
        actor, err = _team_schedule_actor(write=True)
        if err:
            return err
        from backend.storage import team_schedule_store as store

        if request.method == "DELETE":
            if not store.delete_block(block_id, actor_name=actor.get("name", "")):
                return jsonify({"error": "Schedule block not found."}), 404
            return jsonify({"ok": True, "id": block_id})

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid schedule block payload."}), 400
        try:
            updated = store.update_block(block_id, body, actor_name=actor.get("name", ""))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not updated:
            return jsonify({"error": "Schedule block not found."}), 404
        return jsonify({"ok": True, "block": updated})

    @app.route("/api/team-schedule/blocks/bulk", methods=["POST"])
    def api_team_schedule_bulk_blocks():
        actor, err = _team_schedule_actor(write=True)
        if err:
            return err
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid bulk schedule payload."}), 400
        from backend.storage import team_schedule_store as store

        try:
            created = store.create_blocks_bulk(
                body.get("blocks"),
                actor_name=actor.get("name", ""),
                summary_label=str(body.get("summary") or ""),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "blocks": created, "count": len(created)}), 201

    @app.route("/api/team-schedule/year-counts", methods=["GET"])
    def api_team_schedule_year_counts():
        actor, err = _team_schedule_actor(write=False)
        if err:
            return err
        raw_year = str(request.args.get("year") or "").strip()
        try:
            year = int(raw_year) if raw_year else chicago_now().year
        except ValueError:
            return jsonify({"error": "Invalid year parameter."}), 400
        from backend.storage import team_schedule_store as store

        known_ids: set[str] = set()
        dev_ids: set[str] = set()
        dev_names: set[str] = set()
        for u in load_roster():
            uid = str(u.get("id") or "").strip()
            if uid:
                known_ids.add(uid)
            if str(u.get("role") or "").strip().lower() in ("developer", "dev"):
                uname = str(u.get("name") or u.get("username") or "").strip().lower()
                if uid:
                    dev_ids.add(uid)
                if uname:
                    dev_names.add(uname)
        try:
            counts = store.year_day_counts(
                year,
                exclude_user_ids=dev_ids,
                exclude_names_lower=dev_names,
                known_user_ids=known_ids,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        resp = jsonify({"year": year, "counts": counts})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/team-schedule/audit", methods=["GET"])
    def api_team_schedule_audit():
        actor, err = _team_schedule_actor(write=False)
        if err:
            return err
        raw_limit = str(request.args.get("limit") or "60").strip()
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = 60
        from backend.storage import team_schedule_store as store

        resp = jsonify({"entries": store.list_audit_log(limit=limit)})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/api/team-schedule/payroll-settings", methods=["GET", "PUT"])
    def api_team_schedule_payroll_settings():
        actor, err = _team_schedule_actor(write=(request.method == "PUT"))
        if err:
            return err
        from backend.storage import team_schedule_store as store

        if request.method == "GET":
            resp = jsonify({"payroll_settings": store.get_payroll_settings()})
            resp.headers["Cache-Control"] = "no-store"
            return resp

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid payroll settings payload."}), 400
        try:
            saved = store.update_payroll_settings(body, actor_name=actor.get("name", ""))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "payroll_settings": saved})

    @app.route("/api/team-schedule/adjustments", methods=["POST"])
    def api_team_schedule_create_adjustment():
        actor, err = _team_schedule_actor(write=True)
        if err:
            return err
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid adjustment payload."}), 400
        from backend.storage import team_schedule_store as store

        try:
            created = store.create_payroll_adjustment(body, actor_name=actor.get("name", ""))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "adjustment": created}), 201

    @app.route("/api/team-schedule/adjustments/<adj_id>", methods=["PUT", "DELETE"])
    def api_team_schedule_adjustment_item(adj_id):
        actor, err = _team_schedule_actor(write=True)
        if err:
            return err
        from backend.storage import team_schedule_store as store

        if request.method == "PUT":
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return jsonify({"error": "Invalid adjustment payload."}), 400
            try:
                updated = store.update_payroll_adjustment(adj_id, body, actor_name=actor.get("name", ""))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            if not updated:
                return jsonify({"error": "Payroll adjustment not found."}), 404
            return jsonify({"ok": True, "adjustment": updated})

        if not store.delete_payroll_adjustment(adj_id, actor_name=actor.get("name", "")):
            return jsonify({"error": "Payroll adjustment not found."}), 404
        return jsonify({"ok": True, "id": adj_id})

    @app.route("/api/team-schedule/payouts", methods=["GET", "PUT"])
    def api_team_schedule_payouts():
        actor, err = _team_schedule_actor(write=(request.method == "PUT"))
        if err:
            return err
        from backend.storage import team_schedule_store as store

        if request.method == "GET":
            period_key = str(request.args.get("period_key") or "").strip()
            try:
                payouts = store.list_payouts(period_key)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            resp = jsonify({"period_key": period_key, "payouts": payouts})
            resp.headers["Cache-Control"] = "no-store"
            return resp

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid payout payload."}), 400
        try:
            saved = store.upsert_payout(
                str(body.get("period_key") or ""),
                str(body.get("user_id") or ""),
                body,
                actor_name=actor.get("name", ""),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "payout": saved})

    @app.route("/api/team-schedule/payouts/bulk", methods=["POST"])
    def api_team_schedule_payouts_bulk():
        actor, err = _team_schedule_actor(write=True)
        if err:
            return err
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid bulk payout payload."}), 400
        from backend.storage import team_schedule_store as store

        try:
            payouts = store.bulk_upsert_payouts(
                str(body.get("period_key") or ""),
                body.get("members"),
                str(body.get("status") or ""),
                note=str(body.get("note") or ""),
                actor_name=actor.get("name", ""),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "period_key": str(body.get("period_key") or ""), "count": len(payouts), "payouts": payouts})

    @app.route("/api/team-schedule/rates", methods=["PUT", "DELETE"])
    @app.route("/api/team-schedule/rates/<user_id>", methods=["PUT", "DELETE"])
    def api_team_schedule_member_rate(user_id=None):
        actor, err = _team_schedule_actor(write=True)
        if err:
            return err
        from backend.storage import team_schedule_store as store

        if request.method == "DELETE":
            target_uid = user_id if user_id is not None else str(request.args.get("user_id") or "").strip()
            if not target_uid:
                return jsonify({"error": "Team member ID is required."}), 400
            deleted = store.delete_member_rate(target_uid, actor_name=actor.get("name", ""))
            return jsonify({"ok": True, "user_id": target_uid, "deleted": deleted})

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid pay rate payload."}), 400
        target_uid = user_id if user_id is not None else str(body.get("user_id") or "").strip()
        try:
            saved = store.upsert_member_rate(target_uid, body, actor_name=actor.get("name", ""))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "rate": saved})

    return api_team_schedule_overview, api_team_schedule_create_block, api_team_schedule_modify_block
