"""Unit and API tests for persistent Team Schedule storage and routes."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


class TeamScheduleStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "team-schedule.sqlite3")
        self._prev_db = os.environ.get("KURTEX_TEAM_SCHEDULE_DB")
        os.environ["KURTEX_TEAM_SCHEDULE_DB"] = self.db_path

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("KURTEX_TEAM_SCHEDULE_DB", None)
        else:
            os.environ["KURTEX_TEAM_SCHEDULE_DB"] = self._prev_db
        self._tmp.cleanup()

    def test_create_list_update_delete_and_color_persistence(self):
        from backend.storage import team_schedule_store as store

        created = store.create_block(
            {
                "user_name": "Alex Rivera",
                "shift_kind": "morning",
                "start_date": "2026-12-14",
                "end_date": "2026-12-18",
                "start_time": "06:00",
                "end_time": "14:00",
                "color": "emerald",
                "note": "Primary dispatch",
            },
            actor_name="Daniel",
        )
        self.assertTrue(created["id"].startswith("ts_"))
        self.assertEqual(created["user_id"], "member:alex_rivera")
        self.assertEqual(created["title"], "Alex Rivera Morning")
        self.assertEqual(created["color"], "emerald")
        self.assertEqual(created["created_by"], "Daniel")

        # Member color is persisted for subsequent lookups
        colors = store.get_member_colors()
        self.assertEqual(colors["member:alex_rivera"], "emerald")

        # Overlapping range queries return the block, non-overlapping exclude it
        in_range = store.list_blocks("2026-12-17", "2026-12-20")
        self.assertEqual([b["id"] for b in in_range], [created["id"]])
        out_range = store.list_blocks("2026-12-19", "2026-12-25")
        self.assertEqual(out_range, [])

        # Update block fields and color
        updated = store.update_block(
            created["id"],
            {
                "title": "Alex Holiday",
                "shift_kind": "holiday",
                "start_date": "2026-12-21",
                "end_date": "2026-12-24",
                "start_time": "",
                "end_time": "",
                "color": "purple",
                "note": "Approved vacation",
            },
        )
        self.assertIsNotNone(updated)
        self.assertEqual(updated["title"], "Alex Holiday")
        self.assertEqual(updated["shift_kind"], "holiday")
        self.assertEqual(updated["color"], "purple")
        self.assertEqual(store.get_member_colors()["member:alex_rivera"], "purple")

        # Unknown ID update/delete returns None / False
        self.assertIsNone(store.update_block("ts_missing", {"title": "Nope"}))
        self.assertFalse(store.delete_block("ts_missing"))

        # Delete removes the block
        self.assertTrue(store.delete_block(created["id"]))
        self.assertEqual(store.list_blocks("2026-12-01", "2026-12-31"), [])

    def test_reassigning_real_user_block_to_custom_name_detaches_user_id(self):
        from backend.storage import team_schedule_store as store

        created = store.create_block(
            {
                "user_id": "101",
                "user_name": "Alex Rivera",
                "shift_kind": "morning",
                "start_date": "2026-12-16",
                "end_date": "2026-12-16",
                "color": "emerald",
            },
            actor_name="Daniel",
        )
        updated = store.update_block(
            created["id"],
            {"user_id": "", "user_name": "Contractor Bob", "color": "amber"},
        )
        self.assertEqual(updated["user_id"], "member:contractor_bob")
        self.assertEqual(updated["user_name"], "Contractor Bob")
        # Alex's saved color must NOT be overwritten when reassigning to Contractor Bob
        colors = store.get_member_colors()
        self.assertEqual(colors["101"], "emerald")
        self.assertEqual(colors["member:contractor_bob"], "amber")

        # Partial update without user_name preserves existing user_id
        same_user = store.update_block(created["id"], {"title": "Bob Morning Extended"})
        self.assertEqual(same_user["user_id"], "member:contractor_bob")

    def test_validation_rejects_bad_dates_times_kinds_and_spans(self):
        from backend.storage import team_schedule_store as store

        with self.assertRaises(ValueError):
            store.create_block({"user_name": "  ", "start_date": "2026-12-10", "end_date": "2026-12-10"}, "Dev")
        with self.assertRaises(ValueError):
            store.create_block({"user_name": "Sam", "start_date": "2026-02-30", "end_date": "2026-03-01"}, "Dev")
        with self.assertRaises(ValueError):
            store.create_block({"user_name": "Sam", "start_date": "2026-12-15", "end_date": "2026-12-10"}, "Dev")
        with self.assertRaises(ValueError):
            store.create_block({"user_name": "Sam", "start_date": "2026-01-01", "end_date": "2026-04-10"}, "Dev")
        with self.assertRaises(ValueError):
            store.create_block(
                {"user_name": "Sam", "shift_kind": "teleport", "start_date": "2026-12-10", "end_date": "2026-12-10"},
                "Dev",
            )
        with self.assertRaises(ValueError):
            store.create_block(
                {
                    "user_name": "Sam",
                    "start_date": "2026-12-10",
                    "end_date": "2026-12-10",
                    "start_time": "25:00",
                },
                "Dev",
            )
        with self.assertRaises(ValueError):
            store.create_block(
                {
                    "user_name": "Sam",
                    "start_date": "2026-12-10",
                    "end_date": "2026-12-10",
                    "end_time": "12:60",
                },
                "Dev",
            )

    def test_member_pay_rate_upsert_list_delete_and_validation(self):
        from backend.storage import team_schedule_store as store

        self.assertEqual(store.list_member_rates(), {})

        saved = store.upsert_member_rate(
            "101",
            {"user_name": "Alex Rivera", "pay_mode": "hourly", "rate": 21.5, "night_rate": 25.25},
            actor_name="Daniel",
        )
        self.assertEqual(saved["user_id"], "101")
        self.assertEqual(saved["pay_mode"], "hourly")
        self.assertEqual(saved["rate"], 21.5)
        self.assertEqual(saved["night_rate"], 25.25)
        self.assertEqual(saved["updated_by"], "Daniel")

        rates = store.list_member_rates()
        self.assertEqual(rates["101"]["rate"], 21.5)
        self.assertEqual(rates["101"]["night_rate"], 25.25)

        # Switch to per_shift and clear night_rate
        updated = store.upsert_member_rate(
            "101",
            {"user_name": "Alex Rivera", "pay_mode": "per_shift", "rate": 160, "night_rate": ""},
            actor_name="Maria",
        )
        self.assertEqual(updated["pay_mode"], "per_shift")
        self.assertEqual(updated["rate"], 160.0)
        self.assertIsNone(updated["night_rate"])

        # Validation rejects invalid mode, missing/negative/bool/NaN/oversized rates
        for bad in [
            {"pay_mode": "hourly"},
            {"pay_mode": "hourly", "rate": ""},
            {"pay_mode": "weekly", "rate": 500},
            {"pay_mode": "hourly", "rate": -5},
            {"pay_mode": "hourly", "rate": True},
            {"pay_mode": "hourly", "rate": "abc"},
            {"pay_mode": "hourly", "rate": 200000},
            {"pay_mode": "hourly", "rate": 20, "night_rate": -1},
        ]:
            with self.assertRaises(ValueError):
                store.upsert_member_rate("101", bad, actor_name="Daniel")

        # Long custom member slug stays <= 80 chars so rate keys match block user_ids
        long_block = store.create_block(
            {"user_name": "A" * 80, "start_date": "2026-12-16", "end_date": "2026-12-16"},
            actor_name="Daniel",
        )
        self.assertLessEqual(len(long_block["user_id"]), 80)

        self.assertTrue(store.delete_member_rate("101"))
        self.assertFalse(store.delete_member_rate("101"))
        self.assertEqual(store.list_member_rates(), {})

    def test_bulk_create_year_counts_audit_log_payroll_settings_and_adjustments(self):
        from backend.storage import team_schedule_store as store

        # Atomic bulk create rolls back cleanly if any entry is invalid
        with self.assertRaises(ValueError):
            store.create_blocks_bulk(
                [
                    {"user_id": "101", "user_name": "Alex Rivera", "shift_kind": "morning", "start_date": "2026-12-01", "end_date": "2026-12-02"},
                    {"user_id": "101", "user_name": "Alex Rivera", "shift_kind": "teleport", "start_date": "2026-12-03", "end_date": "2026-12-03"},
                ],
                actor_name="Daniel",
            )
        self.assertEqual(store.list_blocks("2026-12-01", "2026-12-31"), [])

        # Valid bulk create inserts all blocks and logs audit entry
        created = store.create_blocks_bulk(
            [
                {"user_id": "101", "user_name": "Alex Rivera", "shift_kind": "morning", "start_date": "2026-03-10", "end_date": "2026-03-12", "start_time": "06:00", "end_time": "14:00"},
                {"user_id": "103", "user_name": "Daniel Dev", "shift_kind": "night", "start_date": "2026-03-11", "end_date": "2026-03-11", "start_time": "22:00", "end_time": "06:00"},
                {"user_id": "102", "user_name": "Maria Popescu", "shift_kind": "day", "start_date": "2026-12-30", "end_date": "2027-01-02", "start_time": "08:00", "end_time": "17:00"},
            ],
            actor_name="Daniel",
            summary_label="Copied 3 shifts",
        )
        self.assertEqual(len(created), 3)

        # Year counts clips cross-year blocks and excludes developer IDs
        counts_2026 = store.year_day_counts(2026, exclude_user_ids={"103"})
        self.assertEqual(counts_2026.get("2026-03-10"), 1)
        self.assertEqual(counts_2026.get("2026-03-11"), 1)  # Dev block excluded
        self.assertEqual(counts_2026.get("2026-12-31"), 1)
        self.assertNotIn("2027-01-01", counts_2026)

        # Payroll settings default neutral and persist manager updates
        defaults = store.get_payroll_settings()
        self.assertEqual(defaults["break_minutes"], 0)
        self.assertFalse(defaults["overtime_enabled"])
        self.assertEqual(defaults["holiday_multiplier"], 1.0)
        self.assertFalse(defaults["paid_vacation"])

        updated_cfg = store.update_payroll_settings(
            {
                "break_minutes": 30,
                "break_min_hours": 6,
                "overtime_enabled": True,
                "overtime_weekly_hours": 40,
                "overtime_multiplier": 1.5,
                "holiday_multiplier": 2.0,
                "paid_vacation": True,
                "paid_sick": True,
                "paid_leave_hours": 8,
            },
            actor_name="Maria",
        )
        self.assertEqual(updated_cfg["break_minutes"], 30)
        self.assertTrue(updated_cfg["overtime_enabled"])
        self.assertEqual(updated_cfg["holiday_multiplier"], 2.0)
        self.assertEqual(store.get_payroll_settings()["break_minutes"], 30)

        with self.assertRaises(ValueError):
            store.update_payroll_settings({"break_minutes": 500}, actor_name="Maria")
        with self.assertRaises(ValueError):
            store.update_payroll_settings({"holiday_multiplier": 0.5}, actor_name="Maria")

        # Payroll adjustments create, list by period, validate, delete
        adj = store.create_payroll_adjustment(
            {"user_id": "101", "user_name": "Alex Rivera", "effective_date": "2026-12-14", "kind": "bonus", "amount": 125.5, "reason": "Weekend coverage"},
            actor_name="Maria",
        )
        self.assertTrue(adj["id"].startswith("adj_"))
        self.assertEqual(adj["amount"], 125.5)
        self.assertEqual(len(store.list_payroll_adjustments("2026-12-01", "2026-12-15")), 1)
        self.assertEqual(len(store.list_payroll_adjustments("2026-12-16", "2026-12-31")), 0)
        with self.assertRaises(ValueError):
            store.create_payroll_adjustment({"user_id": "101", "effective_date": "2026-12-14", "kind": "gift", "amount": 10}, "Maria")
        with self.assertRaises(ValueError):
            store.create_payroll_adjustment({"user_id": "101", "effective_date": "2026-12-14", "kind": "bonus", "amount": 0}, "Maria")
        self.assertTrue(store.delete_payroll_adjustment(adj["id"], actor_name="Maria"))
        self.assertFalse(store.delete_payroll_adjustment(adj["id"], actor_name="Maria"))

        # Audit log captured actions in newest-first order
        audit = store.list_audit_log(limit=20)
        actions = [e["action"] for e in audit]
        self.assertIn("bulk_create", actions)
        self.assertIn("settings_update", actions)
        self.assertIn("adjustment_add", actions)
        self.assertIn("adjustment_delete", actions)


class TeamScheduleApiTest(unittest.TestCase):
    def setUp(self):
        from flask import Flask, jsonify, request, session
        import hmac

        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "team-schedule-api.sqlite3")
        self._prev_db = os.environ.get("KURTEX_TEAM_SCHEDULE_DB")
        os.environ["KURTEX_TEAM_SCHEDULE_DB"] = self.db_path

        self.app = Flask(__name__)
        self.app.secret_key = "test-secret"

        self.roster = [
            {"id": 101, "name": "Alex Rivera", "role": "agent"},
            {"id": 102, "name": "Maria Popescu", "role": "super_admin"},
            {"id": 103, "name": "Daniel Dev", "role": "developer"},
        ]

        def fake_actor(*, write: bool = False):
            user = session.get("user")
            if not user:
                return None, (jsonify({"error": "Sign in required"}), 401)
            if write:
                tok = session.get("workspace_csrf", "")
                if not tok or not hmac.compare_digest(tok, request.headers.get("X-Workspace-CSRF", "")):
                    return None, (jsonify({"error": "Invalid CSRF token"}), 403)
            role = str(user.get("role") or "agent").lower()
            if role not in ("developer", "super_admin", "manager", "admin", "administrator", "owner"):
                return None, (jsonify({"error": "Manager or developer access required"}), 403)
            return {"id": str(user["id"]), "name": user["name"], "role": role}, None

        from api.routes.team_schedule import register as register_team_schedule

        register_team_schedule(
            self.app,
            fake_actor,
            lambda: datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo("America/Chicago")),
            roster_loader=lambda: list(self.roster),
        )
        self.client = self.app.test_client()

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("KURTEX_TEAM_SCHEDULE_DB", None)
        else:
            os.environ["KURTEX_TEAM_SCHEDULE_DB"] = self._prev_db
        self._tmp.cleanup()

    def _login(self, uid: int, name: str, role: str, csrf: str = "csrf-ok"):
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": uid, "name": name, "role": role}
            sess["workspace_csrf"] = csrf

    def test_auth_roles_and_csrf_enforced(self):
        # Unauthenticated -> 401
        self.assertEqual(self.client.get("/api/team-schedule").status_code, 401)
        self.assertEqual(self.client.post("/api/team-schedule/blocks", json={}).status_code, 401)

        # Regular agent -> 403 on read AND write
        self._login(101, "Alex Rivera", "agent")
        self.assertEqual(self.client.get("/api/team-schedule").status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/team-schedule/blocks",
                json={"user_name": "Alex Rivera", "start_date": "2026-12-16", "end_date": "2026-12-16"},
                headers={"X-Workspace-CSRF": "csrf-ok"},
            ).status_code,
            403,
        )

        # Manager missing CSRF -> 403 on write, 200 on read
        self._login(102, "Maria Popescu", "super_admin")
        self.assertEqual(self.client.get("/api/team-schedule").status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/team-schedule/blocks",
                json={"user_name": "Alex Rivera", "start_date": "2026-12-16", "end_date": "2026-12-16"},
            ).status_code,
            403,
        )

    def test_crud_summary_and_cross_month_range(self):
        self._login(103, "Daniel Dev", "developer")
        hdr = {"X-Workspace-CSRF": "csrf-ok"}

        # Malformed JSON -> 400
        bad = self.client.post("/api/team-schedule/blocks", data="not-json", content_type="application/json", headers=hdr)
        self.assertEqual(bad.status_code, 400)

        # Create a Dec shift covering today (2026-12-16) and a Jan block for cross-month test
        r1 = self.client.post(
            "/api/team-schedule/blocks",
            json={
                "user_id": "101",
                "user_name": "Alex Rivera",
                "shift_kind": "morning",
                "start_date": "2026-12-15",
                "end_date": "2026-12-17",
                "start_time": "06:00",
                "end_time": "14:00",
                "color": "emerald",
            },
            headers=hdr,
        )
        self.assertEqual(r1.status_code, 201)
        b1 = r1.get_json()["block"]

        r2 = self.client.post(
            "/api/team-schedule/blocks",
            json={
                "user_id": "102",
                "user_name": "Maria Popescu",
                "shift_kind": "holiday",
                "start_date": "2026-12-16",
                "end_date": "2026-12-18",
                "color": "sky",
            },
            headers=hdr,
        )
        self.assertEqual(r2.status_code, 201)

        r3 = self.client.post(
            "/api/team-schedule/blocks",
            json={
                "user_id": "101",
                "user_name": "Alex Rivera",
                "shift_kind": "night",
                "start_date": "2027-01-05",
                "end_date": "2027-01-06",
            },
            headers=hdr,
        )
        self.assertEqual(r3.status_code, 201)
        b3 = r3.get_json()["block"]

        # GET month=2026-12 includes today summary, roster colors, Cache-Control: no-store
        ov = self.client.get("/api/team-schedule?month=2026-12")
        self.assertEqual(ov.status_code, 200)
        self.assertEqual(ov.headers.get("Cache-Control"), "no-store")
        data = ov.get_json()
        self.assertEqual(data["today"], "2026-12-16")
        self.assertEqual(data["summary"]["scheduled_today"], 1)
        self.assertEqual(data["summary"]["off_today"], 1)
        self.assertEqual([m["name"] for m in data["members"]], ["Alex Rivera", "Daniel Dev", "Maria Popescu"])
        alex = [m for m in data["members"] if m["id"] == "101"][0]
        self.assertEqual(alex["color"], "emerald")

        # Cross-month range query (start/end) returns Jan block too
        cross = self.client.get("/api/team-schedule?start=2026-12-27&end=2027-01-09")
        self.assertEqual(cross.status_code, 200)
        ids = [b["id"] for b in cross.get_json()["blocks"]]
        self.assertIn(b3["id"], ids)

        # Oversized range (> 120d) or inverted range -> 400
        self.assertEqual(self.client.get("/api/team-schedule?start=2026-01-01&end=2026-09-01").status_code, 400)
        self.assertEqual(self.client.get("/api/team-schedule?start=2026-12-20&end=2026-12-10").status_code, 400)

        # PUT updates block; unknown ID -> 404
        up = self.client.put(f"/api/team-schedule/blocks/{b1['id']}", json={"title": "Alex Updated"}, headers=hdr)
        self.assertEqual(up.status_code, 200)
        self.assertEqual(up.get_json()["block"]["title"], "Alex Updated")
        self.assertEqual(self.client.put("/api/team-schedule/blocks/ts_none", json={"title": "X"}, headers=hdr).status_code, 404)

        # DELETE removes block; second delete -> 404
        dl = self.client.delete(f"/api/team-schedule/blocks/{b1['id']}", headers=hdr)
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(self.client.delete(f"/api/team-schedule/blocks/{b1['id']}", headers=hdr).status_code, 404)

    def test_member_rates_api_auth_csrf_and_persistence(self):
        # Unauthenticated & regular agent blocked
        self.assertEqual(self.client.put("/api/team-schedule/rates/101", json={"pay_mode": "hourly", "rate": 20}).status_code, 401)
        self._login(101, "Alex Rivera", "agent")
        self.assertEqual(
            self.client.put(
                "/api/team-schedule/rates/101",
                json={"pay_mode": "hourly", "rate": 20},
                headers={"X-Workspace-CSRF": "csrf-ok"},
            ).status_code,
            403,
        )

        # Manager missing CSRF blocked; with CSRF persists and appears in GET /api/team-schedule
        self._login(102, "Maria Popescu", "super_admin")
        hdr = {"X-Workspace-CSRF": "csrf-ok"}
        self.assertEqual(self.client.put("/api/team-schedule/rates/101", json={"pay_mode": "hourly", "rate": 20}).status_code, 403)
        self.assertEqual(
            self.client.put("/api/team-schedule/rates/101", json={"pay_mode": "invalid", "rate": 20}, headers=hdr).status_code,
            400,
        )

        res = self.client.put(
            "/api/team-schedule/rates/101",
            json={"user_name": "Alex Rivera", "pay_mode": "hourly", "rate": 22.5, "night_rate": 26},
            headers=hdr,
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["rate"]["rate"], 22.5)
        self.assertEqual(res.get_json()["rate"]["night_rate"], 26.0)

        ov = self.client.get("/api/team-schedule?month=2026-12")
        self.assertEqual(ov.status_code, 200)
        rates = ov.get_json()["rates"]
        self.assertEqual(rates["101"]["pay_mode"], "hourly")
        self.assertEqual(rates["101"]["rate"], 22.5)

        # DELETE clears saved rate
        dl = self.client.delete("/api/team-schedule/rates/101", headers=hdr)
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(self.client.get("/api/team-schedule?month=2026-12").get_json()["rates"], {})

        # Non-URL-safe user_id (containing '/') works cleanly via body/query fallback route
        exotic = self.client.put(
            "/api/team-schedule/rates",
            json={"user_id": "team/a?1", "user_name": "Slash Member", "pay_mode": "hourly", "rate": 0, "night_rate": 25},
            headers=hdr,
        )
        self.assertEqual(exotic.status_code, 200)
        self.assertEqual(exotic.get_json()["rate"]["user_id"], "team/a?1")
        self.assertEqual(exotic.get_json()["rate"]["rate"], 0.0)
        self.assertEqual(exotic.get_json()["rate"]["night_rate"], 25.0)
        exotic_del = self.client.delete("/api/team-schedule/rates?user_id=team%2Fa%3F1", headers=hdr)
        self.assertEqual(exotic_del.status_code, 200)
        self.assertTrue(exotic_del.get_json()["deleted"])

    def test_bulk_year_counts_audit_payroll_settings_and_adjustments_api(self):
        # Regular agent blocked on all new read & write routes
        self._login(101, "Alex Rivera", "agent")
        hdr = {"X-Workspace-CSRF": "csrf-ok"}
        self.assertEqual(self.client.get("/api/team-schedule/year-counts?year=2026").status_code, 403)
        self.assertEqual(self.client.get("/api/team-schedule/audit").status_code, 403)
        self.assertEqual(self.client.put("/api/team-schedule/payroll-settings", json={"break_minutes": 30}, headers=hdr).status_code, 403)
        self.assertEqual(self.client.post("/api/team-schedule/blocks/bulk", json={"blocks": []}, headers=hdr).status_code, 403)
        self.assertEqual(self.client.post("/api/team-schedule/adjustments", json={}, headers=hdr).status_code, 403)

        # Manager without CSRF blocked on writes
        self._login(102, "Maria Popescu", "super_admin")
        self.assertEqual(self.client.put("/api/team-schedule/payroll-settings", json={"break_minutes": 30}).status_code, 403)
        self.assertEqual(self.client.post("/api/team-schedule/blocks/bulk", json={"blocks": []}).status_code, 403)

        # Bulk create with valid CSRF
        bulk = self.client.post(
            "/api/team-schedule/blocks/bulk",
            json={
                "summary": "Copy week",
                "blocks": [
                    {"user_id": "101", "user_name": "Alex Rivera", "shift_kind": "morning", "start_date": "2026-04-06", "end_date": "2026-04-08", "start_time": "06:00", "end_time": "14:00"},
                    {"user_id": "103", "user_name": "Daniel Dev", "shift_kind": "night", "start_date": "2026-04-07", "end_date": "2026-04-07", "start_time": "22:00", "end_time": "06:00"},
                ],
            },
            headers=hdr,
        )
        self.assertEqual(bulk.status_code, 201)
        self.assertEqual(bulk.get_json()["count"], 2)

        # Year counts excludes developer (103) cleanly
        yc = self.client.get("/api/team-schedule/year-counts?year=2026")
        self.assertEqual(yc.status_code, 200)
        self.assertEqual(yc.headers.get("Cache-Control"), "no-store")
        self.assertEqual(yc.get_json()["counts"].get("2026-04-07"), 1)
        self.assertEqual(self.client.get("/api/team-schedule/year-counts?year=bad").status_code, 400)

        # Update payroll settings and add adjustment -> reflected in GET /api/team-schedule
        cfg_res = self.client.put(
            "/api/team-schedule/payroll-settings",
            json={"break_minutes": 30, "overtime_enabled": True, "holiday_multiplier": 1.5, "paid_vacation": True},
            headers=hdr,
        )
        self.assertEqual(cfg_res.status_code, 200)
        self.assertEqual(cfg_res.get_json()["payroll_settings"]["break_minutes"], 30)

        adj_res = self.client.post(
            "/api/team-schedule/adjustments",
            json={"user_id": "101", "user_name": "Alex Rivera", "effective_date": "2026-12-16", "kind": "bonus", "amount": 75, "reason": "Holiday cover"},
            headers=hdr,
        )
        self.assertEqual(adj_res.status_code, 201)
        adj_id = adj_res.get_json()["adjustment"]["id"]

        ov = self.client.get("/api/team-schedule?month=2026-12").get_json()
        self.assertEqual(ov["payroll_settings"]["break_minutes"], 30)
        self.assertEqual(len(ov["adjustments"]), 1)
        self.assertEqual(ov["adjustments"][0]["reason"], "Holiday cover")

        # Audit log returns recent entries
        aud = self.client.get("/api/team-schedule/audit?limit=10")
        self.assertEqual(aud.status_code, 200)
        self.assertEqual(aud.headers.get("Cache-Control"), "no-store")
        self.assertGreaterEqual(len(aud.get_json()["entries"]), 3)

        # Edit adjustment via PUT
        ed = self.client.put(
            f"/api/team-schedule/adjustments/{adj_id}",
            json={"kind": "deduction", "amount": 40.25, "effective_date": "2026-12-17", "reason": "Cash advance"},
            headers=hdr,
        )
        self.assertEqual(ed.status_code, 200)
        self.assertEqual(ed.get_json()["adjustment"]["kind"], "deduction")
        self.assertEqual(ed.get_json()["adjustment"]["amount"], 40.25)
        self.assertEqual(ed.get_json()["adjustment"]["reason"], "Cash advance")
        self.assertEqual(self.client.put("/api/team-schedule/adjustments/missing", json={"amount": 10}, headers=hdr).status_code, 404)

        # Delete adjustment
        dl = self.client.delete(f"/api/team-schedule/adjustments/{adj_id}", headers=hdr)
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(self.client.delete(f"/api/team-schedule/adjustments/{adj_id}", headers=hdr).status_code, 404)

    def test_payroll_payout_statuses_store_and_api(self):
        # Regular agent blocked on payout read & write
        self._login(101, "Alex Rivera", "agent")
        hdr = {"X-Workspace-CSRF": "csrf-ok"}
        period = "2026-12-01..2026-12-31"
        self.assertEqual(self.client.get(f"/api/team-schedule/payouts?period_key={period}").status_code, 403)
        self.assertEqual(self.client.put("/api/team-schedule/payouts", json={"period_key": period, "user_id": "101", "status": "paid"}, headers=hdr).status_code, 403)
        self.assertEqual(self.client.post("/api/team-schedule/payouts/bulk", json={"period_key": period, "members": [], "status": "paid"}, headers=hdr).status_code, 403)

        # Manager without CSRF blocked
        self._login(102, "Maria Popescu", "super_admin")
        self.assertEqual(self.client.put("/api/team-schedule/payouts", json={"period_key": period, "user_id": "101", "status": "paid"}).status_code, 403)

        # Validation rejects bad period keys / status
        self.assertEqual(self.client.get("/api/team-schedule/payouts?period_key=bad").status_code, 400)
        self.assertEqual(self.client.put("/api/team-schedule/payouts", json={"period_key": period, "user_id": "101", "status": "wired"}, headers=hdr).status_code, 400)

        # Single payout upsert: pending -> approved -> paid (sets paid_at) -> paid note edit (preserves paid_at) -> pending (clears paid_at)
        r1 = self.client.put(
            "/api/team-schedule/payouts",
            json={"period_key": period, "user_id": "101", "user_name": "Alex Rivera", "status": "approved", "note": "Verified hours"},
            headers=hdr,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.get_json()["payout"]["status"], "approved")
        self.assertEqual(r1.get_json()["payout"]["paid_at"], "")

        r2 = self.client.put(
            "/api/team-schedule/payouts",
            json={"period_key": period, "user_id": "101", "user_name": "Alex Rivera", "status": "paid", "note": "ACH #991"},
            headers=hdr,
        )
        self.assertEqual(r2.status_code, 200)
        paid_at_1 = r2.get_json()["payout"]["paid_at"]
        self.assertTrue(paid_at_1.endswith("Z"))

        r3 = self.client.put(
            "/api/team-schedule/payouts",
            json={"period_key": period, "user_id": "101", "user_name": "Alex Rivera", "status": "paid", "note": "ACH #991 updated"},
            headers=hdr,
        )
        self.assertEqual(r3.get_json()["payout"]["paid_at"], paid_at_1)

        # Bulk mark paid for multiple agents
        bulk = self.client.post(
            "/api/team-schedule/payouts/bulk",
            json={
                "period_key": period,
                "status": "paid",
                "note": "Batch Dec",
                "members": [
                    {"user_id": "101", "user_name": "Alex Rivera"},
                    {"user_id": "102", "user_name": "Maria Popescu"},
                ],
            },
            headers=hdr,
        )
        self.assertEqual(bulk.status_code, 200)
        self.assertEqual(bulk.get_json()["count"], 2)
        self.assertEqual(bulk.get_json()["payouts"]["102"]["status"], "paid")
        self.assertEqual(bulk.get_json()["payouts"]["102"]["note"], "Batch Dec")

        # GET payouts returns persisted map with Cache-Control: no-store
        got = self.client.get(f"/api/team-schedule/payouts?period_key={period}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.headers.get("Cache-Control"), "no-store")
        self.assertEqual(got.get_json()["payouts"]["101"]["status"], "paid")
        self.assertEqual(got.get_json()["payouts"]["102"]["status"], "paid")

        # Reset single agent back to pending clears paid_at
        r4 = self.client.put(
            "/api/team-schedule/payouts",
            json={"period_key": period, "user_id": "102", "user_name": "Maria Popescu", "status": "pending", "note": ""},
            headers=hdr,
        )
        self.assertEqual(r4.get_json()["payout"]["paid_at"], "")


if __name__ == "__main__":
    unittest.main()
