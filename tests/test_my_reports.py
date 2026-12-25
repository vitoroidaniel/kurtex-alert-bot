"""Bugs & Updates for the person who sent a report, through the real endpoints."""
import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
import api.server as server
from backend.storage import board_presence, db, feedback_store, my_reports, preference_store, release_plans, user_store

ANNA, BEN, DEV = 9101, 9102, 9103


class MyReports(unittest.TestCase):
    def setUp(self):
        with db.write_tx(server.DATA_DIR) as conn:
            for table in ("bot_feedback_messages", "bot_feedback_events", "bot_feedback_followers", "bot_feedback", "dashboard_release_notes", "notifications"):
                conn.execute(f"DELETE FROM {table}")
            for uid, name, role in ((ANNA, "Anna", "agent"), (BEN, "Ben", "agent"), (DEV, "Dev", "developer")):
                conn.execute("INSERT OR REPLACE INTO users(id,name,username,role,extra_json,updated_at) VALUES(?,?,?,?,'{}','')", (uid, name, name.lower(), role))
            db.bump_version(conn, "users_version")
        for name in ("clear_cache", "reset_cache", "invalidate_cache"):
            getattr(user_store, name, lambda: None)()
        self.id = feedback_store.create_feedback(user_id=ANNA, user_name="Anna", username="anna", user_role="agent", category="bug", message="Photos do not open", diagnostics={"page": "/cases"})["id"]

    def call(self, who, method, path, **kw):
        client = server.app.test_client()
        with client.session_transaction() as s:
            s["user"] = {"id": who, "first_name": str(who), "role": "developer" if who == DEV else "agent"}
            s["workspace_csrf"] = "t"
        original = server.app.before_request_funcs
        server.app.before_request_funcs = {}
        try:
            return client.open(path, method=method, headers={"X-Workspace-CSRF": "t"}, **kw)
        finally:
            server.app.before_request_funcs = original

    def own(self, who, action, fid=None, **body):
        return self.call(who, "POST", f"/api/bot/feedback/{fid or self.id}/own/{action}", json=body)

    def mine(self, who=ANNA):
        return self.call(who, "GET", "/api/bot/feedback/mine").get_json()

    def patch(self, **body):
        return self.call(DEV, "PATCH", f"/api/bot/feedback/{self.id}", json=body)

    def bells(self, who, kind):
        with db.read_conn(server.DATA_DIR) as conn:
            return conn.execute("SELECT COUNT(*) AS n,COALESCE(SUM(seen),0) AS seen FROM notifications WHERE user_key=? AND data_json LIKE ?", (str(who), f'%"{kind}"%')).fetchone()

    def test_unread_until_opened_and_the_bell_follows(self):
        self.assertEqual(self.mine()["unread"], 0)
        self.assertEqual(self.call(DEV, "POST", f"/api/bot/feedback/{self.id}/messages", json={"message": "Which browser?"}).status_code, 200)
        data = self.mine()
        self.assertEqual((data["unread"], data["items"][0]["unread"], data["items"][0]["last_message"]["text"], data["items"][0]["last_message"]["team"]), (1, True, "Which browser?", True))
        self.assertEqual(self.own(BEN, "seen").status_code, 404)
        self.assertEqual(self.own(ANNA, "seen").status_code, 200)
        self.assertEqual(self.mine()["unread"], 0)
        self.assertEqual(tuple(self.bells(ANNA, "issue_reply")), (1, 1))
        self.call(ANNA, "POST", f"/api/bot/feedback/{self.id}/messages", json={"message": "Chrome"})
        self.assertEqual(self.mine()["unread"], 0)  # own words are not news

    def test_assigning_is_shown_but_not_news(self):
        self.patch(assigned_to=str(DEV))
        item = self.mine()["items"][0]
        self.assertEqual((item["assignee"], item["unread"], item["source"]), ("Dev", False, {"kind": "page", "page": "/cases"}))
        self.assertNotIn("diagnostics", item)
        self.assertEqual(self.bells(ANNA, "issue_status")["n"], 0)
        self.patch(status="in_progress")
        item = self.mine()["items"][0]
        self.assertTrue(item["unread"] and item["started_at"])

    def test_reopen_keeps_the_story(self):
        self.assertEqual(self.own(ANNA, "reopen").status_code, 409)
        self.patch(status="resolved", resolution_reason="New viewer")
        self.assertEqual(self.own(BEN, "reopen").status_code, 404)
        self.assertEqual(self.own(ANNA, "reopen", message="Still broken on my phone").status_code, 200)
        data = self.call(ANNA, "GET", f"/api/bot/feedback/{self.id}/messages").get_json()
        self.assertEqual([(e["kind"], e["note"]) for e in data["events"]], [("resolved", "New viewer"), ("reopened", "")])
        self.assertEqual((data["items"][-1]["message"], data["locked"], self.mine()["items"][0]["status"]), ("Still broken on my phone", False, "open"))

    def test_reopen_an_old_report_without_events(self):
        self.patch(status="resolved", resolution_reason="Before events")
        with db.write_tx(server.DATA_DIR) as conn:
            conn.execute("DELETE FROM bot_feedback_events")
        self.own(ANNA, "reopen")
        self.assertEqual([(e["kind"], e["note"]) for e in my_reports.list_events(self.id)], [("resolved", "Before events"), ("reopened", "")])

    def test_edit_withdraw_and_take_off_the_list(self):
        self.assertEqual(self.own(BEN, "edit", message="Not my report", category="bug").status_code, 404)
        self.assertEqual(self.own(ANNA, "edit", message="abc", category="bug").status_code, 409)
        self.assertEqual(self.own(ANNA, "edit", message="Photos do not open on unit 203", category="ui").status_code, 200)
        self.assertEqual(self.mine()["items"][0]["message"], "Photos do not open on unit 203")
        self.assertEqual(self.own(ANNA, "hide").status_code, 409)
        self.assertEqual(self.own(ANNA, "withdraw").status_code, 200)
        self.assertEqual(self.own(ANNA, "edit", message="Too late now", category="bug").status_code, 409)
        self.assertEqual(self.own(ANNA, "hide").status_code, 200)
        self.assertEqual((self.mine()["items"], self.mine()["total"]), ([], 0))
        self.assertIsNotNone(feedback_store.get_feedback(self.id))  # the team keeps it
        self.patch(status="open")
        self.assertEqual(self.mine()["total"], 1)

    def test_known_problems_show_only_the_teams_words(self):
        self.assertEqual(self.patch(known_title="abc").status_code, 400)
        self.patch(known_title="Photos open slowly")
        known = self.call(BEN, "GET", "/api/bot/feedback/known").get_json()["items"]
        self.assertEqual((known[0]["title"], known[0]["people"], known[0]["own"]), ("Photos open slowly", 1, False))
        self.assertNotIn("Photos do not open", str(known))
        self.assertEqual(self.own(ANNA, "me-too").status_code, 404)  # it is hers already
        self.own(BEN, "me-too"); self.own(BEN, "me-too")
        self.assertEqual(self.call(BEN, "GET", "/api/bot/feedback/known").get_json()["items"][0]["people"], 2)
        self.patch(status="resolved", resolution_reason="Faster now")
        self.assertEqual(self.bells(BEN, "issue_known")["n"], 1)
        self.assertEqual(self.call(BEN, "GET", "/api/bot/feedback/known").get_json()["items"], [])

    def test_an_update_says_which_reports_it_fixed(self):
        self.patch(status="resolved", resolution_reason="Faster now")
        note = self.call(DEV, "POST", "/api/dashboard/releases", json={"title": "Faster photos", "body": "Fixed: photos open", "fixed": [self.id, "fb-nope"]})
        self.assertEqual(note.status_code, 201)
        self.assertEqual(self.mine()["items"][0]["fixed_in"]["title"], "Faster photos")
        read = lambda who: self.call(who, "GET", "/api/dashboard/releases").get_json()["items"][0]["fixed"]
        self.assertEqual(([x["id"] for x in read(ANNA)], read(BEN)), ([self.id], []))
        self.assertEqual((self.bells(ANNA, "issue_fixed")["n"], self.bells(ANNA, "release_update")["n"], self.bells(BEN, "release_update")["n"]), (1, 0, 1))
        self.call(DEV, "DELETE", f"/api/dashboard/releases/{note.get_json()['id']}")
        self.assertIsNone(self.mine()["items"][0]["fixed_in"])

    def test_a_developer_writes_as_the_person_who_sent_it(self):
        own = feedback_store.create_feedback(user_id=DEV, user_name="Dev", username="dev", user_role="developer", category="bug", message="My own report")["id"]
        send = lambda fid, **b: self.call(DEV, "POST", f"/api/bot/feedback/{fid}/messages", json=b)
        self.assertEqual(send(own, message="a detail", **{"as": "reporter"}).get_json()["item"]["sender_role"], "reporter")
        self.assertEqual(send(own, message="an answer").get_json()["item"]["sender_role"], "manager")
        self.assertEqual(send(self.id, message="an answer", **{"as": "reporter"}).get_json()["item"]["sender_role"], "manager")


NOTE = {"title": "Better photos", "body": "Fixed: Photos open full size."}


def later(**kw):
    return (datetime.now(timezone.utc) + timedelta(**kw)).isoformat()


class Plans(unittest.TestCase):
    call, mine, patch, bells = MyReports.call, MyReports.mine, MyReports.patch, MyReports.bells

    def setUp(self):
        MyReports.setUp(self)
        with db.write_tx(server.DATA_DIR) as conn:
            conn.execute("DELETE FROM dashboard_release_plans")

    def feed(self, who=DEV):
        return self.call(who, "GET", "/api/dashboard/releases").get_json()

    def add(self, **body):
        return self.call(DEV, "POST", "/api/dashboard/releases", json={**NOTE, **body})

    def change(self, plan, who=DEV, method="PATCH", **body):
        return self.call(who, method, f"/api/dashboard/releases/planned/{plan}", json=body)

    def make_due(self, plan):
        with db.write_tx(server.DATA_DIR) as conn:
            conn.execute("UPDATE dashboard_release_plans SET publish_at=? WHERE id=?", (later(minutes=-1), plan))

    def test_goes_out_once_at_its_time(self):
        self.patch(status="resolved", resolution_reason="Done")
        plan = self.add(publish_at=later(hours=2), fixed=[self.id]).get_json()["plan"]
        self.assertEqual((self.feed()["items"], len(self.feed()["planned"])), ([], 1))
        self.assertNotIn("planned", self.feed(ANNA))
        self.assertEqual(self.bells(BEN, "release_update")["n"], 0)
        self.assertEqual(release_plans.publish_due(server.DATA_DIR), 0)
        self.make_due(plan)
        self.assertEqual((release_plans.publish_due(server.DATA_DIR), release_plans.publish_due(server.DATA_DIR)), (1, 0))
        feed = self.feed(ANNA)["items"]
        self.assertEqual((len(feed), feed[0]["title"], feed[0]["created_by"], feed[0]["fixed"][0]["id"]), (1, NOTE["title"], "Dev", self.id))
        self.assertEqual((self.bells(BEN, "release_update")["n"], self.bells(ANNA, "issue_fixed")["n"], self.feed()["planned"]), (1, 1, []))

    def test_moved_just_before_it_was_due(self):
        plan = self.add(publish_at=later(hours=1)).get_json()["plan"]
        self.assertEqual(self.change(plan, publish_at=later(days=1)).status_code, 200)
        self.assertIsNone(release_plans.publish_plan(server.DATA_DIR, plan, due=True))
        self.assertEqual(self.change(plan, publish_at=None).status_code, 200)
        self.assertEqual((self.feed()["planned"][0]["publish_at"], release_plans.publish_due(server.DATA_DIR)), ("", 0))

    def test_change_publish_and_delete(self):
        plan = self.add(publish_at=None).get_json()["plan"]
        self.assertEqual(self.change(plan, **{**NOTE, "title": "Other title"}, publish_at=None).status_code, 200)
        self.assertEqual(self.feed()["planned"][0]["title"], "Other title")
        self.assertEqual(self.change(plan, publish_now=True).status_code, 200)
        self.assertEqual(self.change(plan, publish_now=True).status_code, 404)
        self.assertEqual([i["title"] for i in self.feed()["items"]], ["Other title"])
        plan = self.add(publish_at=later(hours=1)).get_json()["plan"]
        self.assertEqual(self.change(plan, method="DELETE").status_code, 200)
        self.assertEqual((self.feed()["planned"], self.change(plan, method="DELETE").status_code), ([], 404))

    def test_a_published_post_is_corrected_quietly(self):
        made = self.add().get_json()["id"]
        path = f"/api/dashboard/releases/{made}"
        with db.write_tx(server.DATA_DIR) as conn:
            conn.execute("UPDATE notifications SET seen=1 WHERE user_key=?", (str(ANNA),))
        new = {"title": "Better photos everywhere", "body": "Fixed: Photos open in full size.", "version": "12"}
        self.assertEqual(self.call(ANNA, "PATCH", path, json=new).status_code, 403)
        self.assertEqual(self.call(DEV, "PATCH", path, json={**new, "title": "no"}).status_code, 400)
        self.assertEqual(self.call(DEV, "PATCH", path, json=new).status_code, 200)
        item = self.feed(ANNA)["items"][0]
        self.assertEqual({k: item[k] for k in new}, new)
        # The same notification with the new words; what was read stays read.
        self.assertEqual((tuple(self.bells(ANNA, "release_update")), tuple(self.bells(BEN, "release_update"))), ((1, 1), (1, 0)))
        with db.read_conn(server.DATA_DIR) as conn:
            self.assertIn("Better photos everywhere", conn.execute("SELECT data_json FROM notifications WHERE user_key=?", (str(BEN),)).fetchone()[0])
        self.assertEqual(self.call(DEV, "DELETE", path).status_code, 200)
        self.assertEqual((self.call(DEV, "PATCH", path, json=new).status_code, self.bells(BEN, "release_update")["n"]), (404, 0))

    def test_refused(self):
        for when in (later(hours=-1), "tomorrow", "2099-01-01T10:00:00Z", "2027-01-01T10:00"):
            self.assertEqual(self.add(publish_at=when).status_code, 400, when)
        plan = self.add(publish_at=None).get_json()["plan"]
        for body in ({}, {"title": "abc", "body": "x", "publish_at": None}, {"publish_at": later(hours=-1)}):
            self.assertEqual(self.change(plan, **body).status_code, 400, body)
        self.assertEqual(self.change(plan, who=ANNA, publish_now=True).status_code, 403)
        self.assertEqual(self.change(plan, who=ANNA, method="DELETE").status_code, 403)
        self.assertEqual(self.feed()["items"], [])

    def test_hidden_people_show_only_while_they_change_a_case(self):
        session = str(uuid.uuid4())
        beat = lambda action, **kw: board_presence.heartbeat(session, ANNA, "Anna", action, data_dir=server.DATA_DIR, **kw)
        seen = lambda **kw: [p["user_id"] for p in board_presence.snapshot(BEN, server.DATA_DIR, **kw)["peers"]]
        preference_store._update_user_section(ANNA, "interface", {"showOnline": True}, data_dir=server.DATA_DIR)
        beat("idle")
        self.assertEqual(seen(), [ANNA])
        preference_store._update_user_section(ANNA, "interface", {"showOnline": False}, data_dir=server.DATA_DIR)
        beat("viewing", case_id="c1")
        self.assertEqual(seen(), [])
        beat("editing", case_id="c1")
        self.assertEqual(seen(), [ANNA])
        beat("idle", field="dashboard:cases", workspace="dashboard")
        self.assertEqual((seen(), seen(workspace="dashboard")), ([], []))

    def test_an_unknown_page_does_not_lose_the_other_settings(self):
        put = lambda **v: self.call(ANNA, "PUT", "/api/preferences/interface", json={"interface": v})
        saved = put(lastPage="report_issue", landingPage="team_schedule", themeAuto=True, homeBrief=False).get_json()["interface"]
        self.assertEqual((saved["lastPage"], saved["landingPage"], saved["themeAuto"], saved["homeBrief"]), ("report_issue", "team_schedule", True, False))
        self.assertEqual(put(lastPage="made_up", notifySound=True).get_json()["interface"]["lastPage"], "report_issue")
        self.assertEqual(put(showOnline="no").status_code, 400)


if __name__ == "__main__":
    unittest.main()
