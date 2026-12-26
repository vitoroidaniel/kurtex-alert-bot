"""Features that were built for the SQLite application, on the PostgreSQL application.

Runs on a disposable import in a local PostgreSQL. Skipped without KURTEX_LOCAL_TEST_PG.
"""
from datetime import datetime, timedelta, timezone
import io
import os
import unittest
from unittest.mock import patch
from urllib.parse import quote

from native_app_fixture import AGENT, DEVELOPER, MANAGER, OTHER, native_app

PERIOD = "2026-12-14..2026-12-20"
PNG = b"\x89PNG\r\n\x1a\n" + b"fixture"


class KnowledgeOriginals:
    def __init__(self):
        self.data = {}

    def read(self, item):
        return self.data.get((item or {}).get("file"))

    def keep(self, item, raw, ext):
        item["file"], item["file_size"] = item["id"] + ext, len(raw)
        self.data[item["file"]] = (raw, ext)

    def drop(self, item):
        self.data.pop(item.get("file"), None)


@unittest.skipUnless(os.environ.get("KURTEX_LOCAL_TEST_PG"), "needs a local PostgreSQL")
class NativeFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.context = native_app(knowledge_files=KnowledgeOriginals())
        cls.app, cls.services, sign_in = cls.context.__enter__()
        cls.addClassCleanup(cls.context.__exit__, None, None, None)
        cls.agent, cls.manager, cls.developer, cls.other = map(sign_in, (AGENT, MANAGER, DEVELOPER, OTHER))

    def report(self, text="The board does not load"):
        return self.agent("POST", "/api/bot/feedback", 201, json={"message": text, "diagnostics": {"page": "cases"}})["item"]["id"]

    def test_the_control_center_sees_the_load(self):
        self.agent("GET", "/api/cases")
        self.agent("GET", "/api/developer/operations", 403)
        told = self.developer("GET", "/api/developer/operations")
        self.assertTrue(told["endpoints"])
        self.assertGreater(told["api"]["count"], 0)
        self.assertGreater(told["storage"]["reads"]["count"], 0)
        self.assertEqual((told["storage_engine"], told["bot"], told["backup"]["state"], told["resources"]["disk"]),
                         ("postgresql", {"heartbeat_at": None, "polling_running": None}, "external", {}))
        self.assertNotIn("sqlite", told)
        ask = lambda command, status=200: self.developer("POST", "/api/developer/database", status, json={"command": command})
        self.assertEqual({part["name"] for part in ask("storage health")["databases"]}, {"domain", "core", "security", "aux", "sheets", "ai"})
        self.assertTrue(all(part["bytes"] > 0 for part in ask("storage health")["databases"]))
        self.assertEqual((ask("backup list")["points"], ask("backup status")["provider"]), ([], "railway"))
        self.assertIn("Railway", ask("backup now", 503)["error"])
        costs = ask("expense diagnostics")
        self.assertTrue(costs["read_only"])
        self.assertGreaterEqual(costs["counts"]["scanned"], 4)
        one = self.developer("POST", "/api/developer/database", json={"command": "expense diagnostics", "case_id": "synthetic-case-3"})
        self.assertEqual([(row["case_id"], row["repair_amount"]) for row in one["examples"]], [("synthetic-case-3", "125.75")])
        self.developer("POST", "/api/developer/database", 404, json={"command": "expense diagnostics", "case_id": "nowhere"})

    def test_only_changed_cases_are_read_again(self):
        from psycopg import sql
        from backend.core import case_snapshot
        from backend.infrastructure import postgres_case_reader as module
        reader = self.services.cases
        cases = {case["id"]: case for case in reader.report_candidates()}
        self.assertGreaterEqual(len(cases), 4)

        def change(old, new):
            with reader.pg.transaction() as conn:
                conn.execute(sql.SQL("UPDATE {} SET data_json=replace(data_json,%s,%s) WHERE id='synthetic-case-1'").format(reader.cases), (old, new))
        with patch.object(module, "normalize", side_effect=case_snapshot.normalize) as parsed:
            cases["synthetic-case-1"]["status"] = "changed by the caller"
            again = reader.report_candidates()
            self.assertEqual(parsed.call_count, 0)
            self.assertNotIn("changed by the caller", [case["status"] for case in again])
            change("QA-100", "QA-777")
            self.assertEqual([case["unit_number"] for case in reader.report_candidates() if case["id"] == "synthetic-case-1"], ["QA-777"])
            self.assertEqual(parsed.call_count, 1)
            change("QA-777", "QA-100")
            self.assertEqual(reader.report_candidates(), again)

    def test_the_browser_icon_needs_no_login(self):
        answer = self.app.test_client().get("/favicon.ico")
        self.assertEqual((answer.status_code, answer.mimetype), (200, "image/png"))
        self.assertNotIn("no-store", answer.headers["Cache-Control"])
        answer.close()

    def test_every_page_opens(self):
        failed = []
        for rule in self.app.url_map.iter_rules():
            if "GET" not in rule.methods or rule.arguments or rule.endpoint in ("api_native_workspace_stream", "native_workspace_socket", "logout"):
                continue
            response = self.developer.client.get(rule.rule)
            if response.status_code >= 500 and response.status_code != 503:
                failed.append((rule.rule, response.status_code))
        self.assertEqual(failed, [])

    def test_reports_of_the_sender(self):
        fid = self.report()
        own = f"/api/bot/feedback/{fid}/own/"
        self.other("POST", own + "seen", 404, json={})
        self.manager("PATCH", f"/api/bot/feedback/{fid}", json={"status": "in_progress", "known_title": "The board is slow"})
        self.assertEqual(self.agent("GET", "/api/bot/feedback/unread")["unread"], 1)
        self.agent("POST", own + "seen", json={})
        self.assertEqual(self.agent("GET", "/api/bot/feedback/unread")["unread"], 0)
        self.assertIn(fid, [item["id"] for item in self.other("GET", "/api/bot/feedback/known")["items"]])
        self.other("POST", own + "me-too", json={"on": True})
        self.manager("PATCH", f"/api/bot/feedback/{fid}", json={"status": "resolved", "resolution_reason": "Fixed today"})
        self.assertTrue(any(n["type"] == "issue_known" for n in self.other("GET", "/api/notifications")["items"]))
        self.agent("POST", own + "edit", 409, json={"message": "A different text", "category": "bug"})
        self.agent("POST", own + "reopen", json={"message": "It is still slow"})
        messages = self.agent("GET", f"/api/bot/feedback/{fid}/messages")
        self.assertIn("reopened", [event["kind"] for event in messages["events"]])
        self.agent("POST", own + "edit", json={"message": "It is slow since today", "category": "performance"})
        self.agent("POST", own + "withdraw", json={})
        self.agent("POST", own + "hide", json={})
        self.assertNotIn(fid, [item["id"] for item in self.agent("GET", "/api/bot/feedback/mine")["items"]])
        self.agent("POST", own + "unknown", 404, json={})

    def test_report_files_and_deletion(self):
        fid = self.report("A picture of the problem")
        sent = self.agent("POST", f"/api/bot/feedback/{fid}/messages", data={"file": (io.BytesIO(PNG), "board.png")})["item"]
        media = f"/api/bot/feedback/{fid}/media/{sent['id']}"
        self.assertEqual(self.agent("GET", media).data, PNG)
        self.other("GET", media, 404)
        self.manager("DELETE", f"/api/bot/feedback/{fid}")
        self.agent("GET", f"/api/bot/feedback/{fid}/messages", 404)

    def test_updates_planned_corrected_and_removed(self):
        note = {"title": "Faster board", "body": "The board opens faster now.", "version": "12.26"}
        self.manager("POST", "/api/dashboard/releases", 403, json=note)
        fid = self.report("The board is slow for me")
        self.manager("PATCH", f"/api/bot/feedback/{fid}", json={"status": "resolved", "resolution_reason": "Faster query"})
        plan = self.developer("POST", "/api/dashboard/releases", 201, json={**note, "fixed": [fid], "publish_at": None})["plan"]
        self.assertNotIn("planned", self.agent("GET", "/api/dashboard/releases"))
        self.developer("PATCH", f"/api/dashboard/releases/planned/{plan}", json={"publish_at": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()})
        release = self.developer("PATCH", f"/api/dashboard/releases/planned/{plan}", json={"publish_now": True})["id"]
        self.developer("DELETE", f"/api/dashboard/releases/planned/{plan}", 404)
        item = next(i for i in self.agent("GET", "/api/dashboard/releases")["items"] if i["id"] == release)
        self.assertTrue(item["fixed"])

        self.assertTrue(any(n["type"] == "issue_fixed" for n in self.agent("GET", "/api/notifications")["items"]))

        def told():
            return [n["title"] for n in self.other("GET", "/api/notifications")["items"] if n.get("report_id") == f"release-{release}"]
        self.assertEqual(told(), ["Kurtex update: Faster board"])
        self.developer("PATCH", f"/api/dashboard/releases/{release}", json={**note, "title": "Much faster board"})
        self.assertEqual(told(), ["Kurtex update: Much faster board"])
        self.developer("DELETE", f"/api/dashboard/releases/{release}")
        self.assertEqual(told(), [])

    def test_a_planned_update_goes_out_by_itself_once(self):
        from backend.storage import db, release_plans
        with db.using_database(self.services.parts.catalog.stores):
            release_plans.save(None, {"version": "", "title": "On time", "body": "It went out.", "fixed": []}, "2020-01-01T00:00:00+00:00", "QA")
            self.assertEqual([release_plans.publish_due(None), release_plans.publish_due(None)], [1, 0])

    def test_own_notifications_can_be_deleted(self):
        self.report("Something for the developers")
        ids = [n["id"] for n in self.developer("GET", "/api/notifications")["items"]]
        self.agent("POST", "/api/notifications/delete", json={"ids": ids[:200]})
        self.assertEqual(len(self.developer("GET", "/api/notifications")["items"]), len(ids))
        self.developer("POST", "/api/notifications/delete", json={"ids": ids[:200]})
        self.assertEqual(self.developer("GET", "/api/notifications")["items"], [])

    def test_payouts_and_adjustments(self):
        base = "/api/team-schedule"
        self.agent("GET", base + "/payouts?period_key=" + PERIOD, 403)
        body = {"period_key": PERIOD, "user_id": str(AGENT), "user_name": "Alex Agent", "status": "paid"}
        self.manager("PUT", base + "/payouts", json=body)
        self.manager("POST", base + "/payouts/bulk", json={"period_key": PERIOD, "status": "paid",
                     "members": [{"user_id": str(OTHER), "user_name": "Olga Other"}]})
        paid = self.manager("GET", base + "/payouts?period_key=" + PERIOD)["payouts"]
        self.assertEqual({paid[str(uid)]["status"] for uid in (AGENT, OTHER)}, {"paid"})
        created = self.manager("POST", base + "/adjustments", 201, json={"user_id": str(AGENT), "user_name": "Alex Agent",
                               "kind": "bonus", "effective_date": "2026-12-20", "amount": 50})["adjustment"]
        changed = self.manager("PUT", f"{base}/adjustments/{created['id']}", json={"amount": 75.5})["adjustment"]
        self.assertEqual(changed["amount"], 75.5)
        self.assertTrue(self.manager("GET", base + "/audit")["entries"])

    def test_parts_identity_evidence_and_searches(self):
        part = self.manager("POST", "/api/parts-manual", 201, json={"part_number": "QA-778", "name": "Brake chamber",
                            "manufacturer": "QA", "category": "brakes"})["item"]
        url = "/api/parts-manual/" + part["id"]
        self.agent("POST", url + "/confirm-identity", 403, json={"confirmed": True, "name": part["name"]})
        self.manager("POST", url + "/confirm-identity", json={"confirmed": True, "name": part["name"]})
        self.assertEqual(self.services.parts.catalog.get_verified_identity("QA-778")[0], part["name"])
        self.manager("PUT", url, json={"summary": "Holds the parking brake.", "specs": []})
        current = self.manager("PUT", url, json={"summary": "", "name": "QA-778"})["item"]
        self.assertEqual([current["summary"], current["name"]], ["Holds the parking brake.", "Brake chamber"])
        self.manager("POST", url + "/confirm-details", json={"confirmed": True, "expected_updated_at": current["updated_at"], "fields": ["summary"]})
        self.manager("POST", url + "/image-feedback", json={"decision": "rejected", "image_url": "https://www.finditparts.com/a.jpg"})
        self.assertEqual(self.agent("GET", url + "/intelligence")["price_history"], [])
        self.agent("GET", "/api/parts-manual/suppliers", 403)
        supplier = self.developer("GET", "/api/parts-manual/suppliers")["suppliers"][0]
        self.developer("PUT", "/api/parts-manual/suppliers", json={"domain": supplier["domain"], "enabled": False, "priority": 5})
        search = self.agent("POST", "/api/parts-manual/enrichment-jobs", 202, json={"part_number": "QA-779", "name": "Hose"})["job_id"]
        self.other("GET", "/api/parts-manual/enrichment-jobs/" + search, 404)
        self.assertEqual(self.agent("DELETE", "/api/parts-manual/enrichment-jobs/" + search)["status"], "cancelled")

    def test_knowledge_original_and_settings(self):
        item = self.developer("POST", "/api/ai/knowledge/upload", 201, data={"file": (io.BytesIO(b"Drain the water separator."), "note.txt")})
        self.assertEqual(self.developer("GET", f"/api/ai/knowledge/{item['id']}/file").data, b"Drain the water separator.")
        self.developer("DELETE", f"/api/ai/knowledge/{item['id']}")
        self.developer("GET", f"/api/ai/knowledge/{item['id']}/file", 404)
        self.agent("GET", "/api/ai/settings", 403)
        saved = self.developer("GET", "/api/ai/settings")
        changed = {**saved["settings"], "name": "Kurtex Helper"}
        self.assertEqual(self.developer("PUT", "/api/ai/settings", json={"settings": changed, "updated_at": saved["updated_at"]})["settings"]["name"], "Kurtex Helper")
        self.developer("PUT", "/api/ai/settings", 409, json={"settings": changed, "updated_at": saved["updated_at"]})

    def test_home_categories_and_highlights(self):
        home = self.agent("GET", "/api/home/overview")
        self.assertEqual({"board", "attention", "week", "findings", "shift", "version"} - set(home), set())
        self.assertEqual(home["board"]["open"], sum(lane["count"] for lane in home["board"]["lanes"]))
        self.assertTrue(self.agent("GET", "/api/cases/categories")["categories"])
        self.assertEqual(self.developer("GET", "/api/fleet_expenses/highlights")["text"], "")


    def test_the_quick_case_list_is_the_same_as_the_complete_one(self):
        """"source=any" filters nothing, but it takes the way that knows every filter."""
        for cid in ("qa-list-open", "qa-list-assigned"):
            self.services.lifecycle.create_case(cid, "Fixture Driver", "driver", "Fleet Operations", "Brake repair")
        self.services.lifecycle.assign_case("qa-list-assigned", AGENT, "Alex Agent", "alex")
        unit = next(c for c in self.services.cases.report_candidates() if c.get("unit_number"))
        category = self.agent("GET", "/api/cases?filter=all&limit=1")["cases"][0]["issue_category"]
        filters = ["", "&status=open", "&status=assigned", "&status=done", "&hide=missed", "&lite=1", "&unit_tag=" + quote(unit["unit_number"]), "&unit_tag=none",
                   "&category=" + quote(category), "&category=nothing", "&exclude_test=1", "&include_test=1"]
        for kind in ("all", "active", "missed", "workspace_closed", "testing"):
            for more in filters:
                url = "/api/cases?filter=" + kind + more
                self.assertEqual(self.agent("GET", url), self.agent("GET", url + "&source=any"), url)
        self.assertEqual(self.agent("GET", "/api/cases?filter=all&unit_tag=none")["total"], 0)
        self.assertEqual(self.agent("GET", "/api/cases?filter=all&category=nothing")["total"], 0)
        listed = {c["full_id"] for c in self.agent("GET", "/api/cases?filter=all&status=open")["cases"]}
        self.assertLessEqual({"qa-list-open", "qa-list-assigned"}, listed)

    def test_cases_carry_the_findings_about_the_fleet(self):
        from backend.core.app_time import chicago_now
        case = next(c for c in self.services.cases.report_candidates() if c.get("unit_number"))
        day = chicago_now().isoformat()
        repeated = [{**case, "id": "finding-%d" % n, "opened_at": day, "issue_text": "Air brake leak", "status": "assigned"} for n in range(4)]
        with patch("api.routes.native_common.db.get_version", return_value="findings"), \
                patch.object(self.services.cases, "report_candidates", return_value=repeated):
            rows = self.agent("GET", "/api/cases?filter=all&source=any")["cases"]
        self.assertTrue(rows and all(row["ki_tags"] for row in rows))

    def test_background_jobs_of_the_worker_service(self):
        """The worker process chooses the import once; nothing here runs inside a request."""
        from threading import Event, Thread
        from backend.ai.parts.identity import use_identity_source
        import psycopg
        from backend.infrastructure import store_workers
        from backend.infrastructure.postgres_parts_manual import PostgresPartsManual
        from backend.storage import db, parts_catalog_maintenance, release_plans
        self.manager("POST", "/api/parts-manual", 201, json={"part_number": "QA-882", "name": "Slack adjuster"})
        search = self.agent("POST", "/api/parts-manual/enrichment-jobs", 202, json={"part_number": "QA-881", "name": "Chamber"})["job_id"]
        failed = []

        def work():
            stop = Event()
            try:
                # With the rights of the worker service, which may not change cases or people.
                pg, ident = self.app.extensions["worker_database"], self.services.import_id
                store_workers.choose_database(PostgresPartsManual(pg, "kurtex_aux_" + ident))
                with self.assertRaises(psycopg.errors.InsufficientPrivilege), pg.transaction() as conn:
                    conn.execute("DELETE FROM kurtex_domain_" + ident + ".cases")
                past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
                with db.write_tx(None) as conn:
                    conn.execute("INSERT INTO dashboard_release_plans(version,title,body,created_by,created_at,publish_at,fixed_json) VALUES(?,?,?,?,?,?,?)",
                                 ("9.9", "Planned by the worker", "Body", "Dan", past, past, "[]"))
                with patch.dict(os.environ, {"PARTS_ENGINE_MAINTENANCE": "1"}), \
                        patch("backend.ai.parts_ai_lookup.enrich_part_with_ai", return_value={"draft": {"part_number": "QA-881"}}), \
                        patch.object(parts_catalog_maintenance, "check_part", return_value="ok") as checked:
                    jobs = {job.name: job for job in store_workers.jobs(parts=True, ai=None)}
                    self.assertEqual(set(jobs), {"planned-updates", "parts-enrichment", "parts-maintenance"})
                    self.assertTrue(jobs["parts-enrichment"].step())
                    self.assertFalse(jobs["parts-enrichment"].step())
                    jobs["planned-updates"].step()
                    jobs["parts-maintenance"].step()
                    self.assertEqual(checked.call_count, 1)
                    self.assertFalse(release_plans.publish_due(None))
                    jobs["planned-updates"].start(stop)
                    self.assertTrue(jobs["planned-updates"].alive())
                    stop.set()
                    jobs["planned-updates"].thread.join(10)
                    self.assertFalse(jobs["planned-updates"].alive())
            except BaseException as exc:
                failed.append(exc)
            finally:
                stop.set()
                db.use_database(None)
                use_identity_source(None)
        worker = Thread(target=work)
        worker.start()
        worker.join(60)
        if failed:
            raise failed[0]
        self.assertEqual(self.agent("GET", "/api/parts-manual/enrichment-jobs/" + search)["status"], "complete")
        with db.using_database(self.services.parts.catalog.stores), db.read_conn(None) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dashboard_release_notes WHERE title=?", ("Planned by the worker",)).fetchone()[0], 1)
            self.assertTrue(conn.execute("SELECT COUNT(*) FROM notifications WHERE data_json LIKE ?", ("%Planned by the worker%",)).fetchone()[0])
            self.assertEqual(conn.execute("SELECT status FROM parts_maintenance_state").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
