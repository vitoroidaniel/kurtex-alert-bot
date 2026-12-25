"""Isolated Flask integration check; no production credentials or network calls."""
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest

from tests import signed_in  # noqa: F401
from unittest.mock import patch

class OpsPermissions(unittest.TestCase):
    @unittest.skipIf("api.server" in sys.modules, "Needs its own process: python -m unittest discover -s tests -p test_ops_permissions.py")
    def test_authorization_and_file_dependencies(self):
        from PIL import Image
        from pypdf import PdfReader, PdfWriter
        pdf=io.BytesIO()
        writer=PdfWriter()
        writer.add_blank_page(width=200,height=200)
        writer.write(pdf)
        pdf.seek(0)
        self.assertEqual(len(PdfReader(pdf).pages),1)
        image=io.BytesIO()
        Image.new("RGB",(40,20)).save(image,"PNG")
        image.seek(0)
        with Image.open(image) as im:
            self.assertEqual(im.size,(40,20))
        with tempfile.TemporaryDirectory() as folder:
            os.environ["DATA_DIR"]=folder
            os.environ["KURTEX_BACKUP_DATA_DIR"]=folder
            os.environ["API_SESSION_SECRET"]="isolated-test-key-only-not-production"
            from api import server
            from backend.storage import db, user_store, web_security
            self.assertEqual(server.DATA_DIR,Path(folder))
            user_store.add_user(101,"Test Agent","","agent")
            user_store.add_user(102,"Test Developer","","developer")
            client=server.app.test_client()
            self.assertEqual(client.get("/health/ready").status_code,200)
            self.assertEqual(client.get("/api/developer/operations").status_code,401)
            self.assertEqual(client.post("/api/developer/database",json={"command":"db stats"}).status_code,401)
            def login(uid,role):
                token=web_security.issue(folder,uid,"test")
                with client.session_transaction() as session:
                    session["user"]={"id":uid,"role":role}
                    session["web_session_id"]=token
                    session["workspace_csrf"]="test-csrf"
                return token
            # Preserve the original endpoint names and HTTP contracts.
            routes={
                "api_notifications":("/api/notifications",{"GET"}),
                "api_notification_seen":("/api/notifications/<nid>/seen",{"POST"}),
                "api_notifications_seen_all":("/api/notifications/seen-all",{"POST"}),
                "api_overview_preferences":("/api/preferences/overview",{"GET","PUT"}),
                "api_interface_preferences":("/api/preferences/interface",{"GET","PUT"}),
                "api_home_grid_preferences":("/api/preferences/home-grid",{"GET","PUT"}),
                "api_home_notes":("/api/preferences/home-notes",{"GET","PUT"}),
                "api_smart_lists":("/api/smart-lists",{"GET","POST"}),
                "api_smart_list":("/api/smart-lists/<list_id>",{"GET","DELETE","PUT","PATCH"}),
                "api_smart_lists_history":("/api/smart-lists/history",{"GET"}),
                "api_smart_lists_bulk":("/api/smart-lists/<list_id>/entries/bulk",{"POST"}),
                "api_shifts":("/api/shifts",{"GET","POST"}),
                "api_shift_item":("/api/shifts/<shift_id>",{"PATCH","DELETE"}),
                "api_shift_user_assignments":("/api/shifts/users/<int:user_id>",{"PUT"}),
                "api_shifts_on_duty":("/api/shifts/on-duty",{"GET"}),
            }
            for endpoint,(path,methods) in routes.items():
                rule=next(r for r in server.app.url_map.iter_rules(endpoint) if r.rule==path)
                self.assertEqual(rule.methods-{"HEAD","OPTIONS"},methods)
                self.assertIs(server.app.view_functions[endpoint],getattr(server,endpoint))
            for path in ("/api/notifications","/api/preferences/overview","/api/preferences/home-notes","/api/smart-lists","/api/shifts"):
                self.assertEqual(client.get(path).status_code,401,path)
            login(101,"developer")  # forged/stale role must not elevate live agent
            headers={"X-Workspace-CSRF":"test-csrf"}
            # Preferences are scoped to the session owner, not a user id in the request.
            self.assertEqual(client.put("/api/preferences/home-notes",json={"notes":[{"id":"note1","text":"Agent only","done":False}]},headers=headers).status_code,200)
            self.assertEqual(client.get("/api/preferences/home-notes").get_json()["notes"][0]["text"],"Agent only")
            for path in ("/api/preferences/overview","/api/preferences/home-grid","/api/preferences/home-notes","/api/preferences/interface"):
                self.assertEqual(client.put(path,json=["invalid"],headers=headers).status_code,400,path)
            self.assertEqual(client.post("/api/smart-lists",json={"name":"Unauthorized"},headers=headers).status_code,403)
            self.assertEqual(client.post("/api/shifts",json={},headers=headers).status_code,403)
            import json
            with db.write_tx(folder) as conn:
                for uid in (101,102):
                    item={"id":"notice-"+str(uid),"user":str(uid),"kind":"general","title":"Private","seen":False,"created_at":"2026-12-10T10:00:00Z"}
                    conn.execute("INSERT INTO notifications(id,user_key,created_at,seen,data_json) VALUES(?,?,?,?,?)",(item["id"],str(uid),item["created_at"],0,json.dumps(item)))
            self.assertEqual([n["id"] for n in client.get("/api/notifications").get_json()["items"]],["notice-101"])
            self.assertEqual(client.post("/api/notifications/notice-102/seen",headers=headers).status_code,200)
            with db.read_conn(folder) as conn:
                self.assertEqual(conn.execute("SELECT seen FROM notifications WHERE id='notice-102'").fetchone()[0],0)
            self.assertEqual(client.get("/api/developer/operations").status_code,403)
            self.assertEqual(client.post("/api/developer/security",json={"command":"status"},headers={"X-Workspace-CSRF":"test-csrf"}).status_code,403)
            token=login(102,"developer")
            self.assertFalse(client.get("/api/preferences/home-notes").get_json()["notes"])
            self.assertEqual(client.post("/api/smart-lists",json=["invalid"],headers=headers).status_code,400)
            self.assertEqual(client.post("/api/shifts",json=["invalid"],headers=headers).status_code,400)
            self.assertEqual(client.get("/api/shifts/on-duty").status_code,200)
            # Legacy JSON is imported once, with subsequent writes only in SQLite.
            note_file=Path(folder)/"knowledge_notes.json"
            original='[{"id":"legacy","note":"Preserved","part":"brakes"}]'
            note_file.write_text(original)
            self.assertEqual(client.get("/api/knowledge_notes").get_json()["items"][0]["note"],"Preserved")
            created=client.post("/api/knowledge_notes",json={"note":"New note","part":"brakes"},headers=headers)
            self.assertEqual(created.status_code,201)
            note_id=created.get_json()["id"]
            self.assertEqual(client.put("/api/knowledge_notes/"+note_id,json={"note":"Edited"},headers=headers).status_code,200)
            self.assertEqual(client.delete("/api/knowledge_notes/"+note_id,headers=headers).status_code,200)
            self.assertEqual(client.get("/api/knowledge_notes").get_json()["items"][0]["note"],"Preserved")
            self.assertEqual(note_file.read_text(),original)
            ki=Path(folder)/"kurtex_intelligence_state.json"
            ki.write_text('{"legacy":{"state":"watching"}}')
            self.assertEqual(client.post("/api/kurtex_intelligence/state",json={"id":"new","state":"resolved"},headers=headers).status_code,200)
            self.assertEqual(server._load_ki_state()["legacy"]["state"],"watching")
            self.assertEqual(server._load_ki_state()["new"]["state"],"resolved")
            self.assertEqual(ki.read_text(),'{"legacy":{"state":"watching"}}')
            # Isolated persisted case plus original attachment/version API.
            from backend.storage import case_store, attachment_bucket
            case={"id":"domain-test-case","status":"reported","source":"workspace","agent_id":102,
                  "opened_at":"2026-12-09T12:00:00+00:00","reported_at":"2026-12-09T12:00:00+00:00",
                  "updated_at":"2026-12-09T12:00:00+00:00","vehicle_type":"truck","unit_number":"QA-900",
                  "issue_text":"Brake repair","amount":"125.50","shop_info":"QA shop","workspace_notes":[],"workspace_attachments":[]}
            with db.write_tx(folder) as conn:
                case_store._upsert_case_row(conn,case)
            with patch.object(server,"load_cases",return_value=[case]):
                result=client.get("/api/cases?filter=all&lite=1&search=QA-900&limit=1")
                self.assertEqual(result.status_code,200,result.get_json())
                self.assertEqual(result.get_json()["total"],1)
                self.assertEqual(result.get_json()["cases"][0]["full_id"],case["id"])
                self.assertEqual(client.get("/api/cases?start=not-a-date").status_code,400)
                result=client.get("/api/fleet_expenses?start=2026-12-01&end=2026-12-10")
                self.assertEqual(result.status_code,200,result.get_json())
                self.assertEqual(result.get_json()["total_cents"],12550)
                self.assertEqual(client.get("/api/fleet_expenses?min_cents=-1").status_code,400)
                self.assertEqual(client.get("/api/unit?unit=QA-900").get_json()["total"],1)
                self.assertEqual(client.get("/api/issue_search?q=QA-900").get_json()["total_matches"],1)
                result=client.get("/api/fleet")
                self.assertEqual(result.status_code,200,result.get_json())
                self.assertEqual(result.get_json()["insights_summary"]["total_cost_cents"],12550)
                result=client.get("/api/case?id="+case["id"])
                self.assertEqual(result.status_code,200,result.get_json())
                self.assertEqual(result.get_json()["expense_resolution"]["total_cents"],12550)
            base="/api/workspace/cases/"+case["id"]+"/attachments"
            self.assertEqual(client.post(base+"/bulk",json={"action":"delete","ids":"bad"},headers=headers).status_code,400)
            self.assertEqual(client.post(base+"/bulk",json={"action":"delete","ids":["a"]*101},headers=headers).status_code,400)
            self.assertEqual(client.post(base,data={"file":(io.BytesIO(b"sample"),"receipt.txt")}).status_code,403)
            with patch.object(attachment_bucket,"enqueue_mirror",return_value=None):
                upload=client.post(base,data={"file":(io.BytesIO(b"sample"),"receipt.txt")},headers=headers)
                self.assertEqual(upload.status_code,200,upload.get_json())
                aid=upload.get_json()["id"]
                self.assertEqual(client.get(base+"/"+aid).data,b"sample")
                self.assertEqual(client.patch(base+"/"+aid,json=["bad"],headers=headers).status_code,400)
                version=client.post(base+"/"+aid+"/versions",data={"file":(io.BytesIO(b"revised"),"receipt.txt")},headers=headers)
                self.assertEqual(version.status_code,200,version.get_json())
                self.assertEqual(client.get(base+"/"+aid).data,b"revised")
            with db.read_conn(folder) as conn:
                self.assertEqual(conn.execute("SELECT amount FROM cases WHERE id=?",(case["id"],)).fetchone()[0],"125.50")
            self.assertEqual(client.get("/api/developer/operations").status_code,200)
            self.assertEqual(client.post("/api/developer/security",json={"command":"status"}).status_code,403)
            self.assertEqual(client.post("/api/developer/security",json={"command":"status"},headers={"X-Workspace-CSRF":"test-csrf"}).status_code,200)
            from backend.web_account_codes import issue_code
            from backend.storage.authenticator_qr import enrollment_uri
            import base64
            from urllib.parse import urlsplit, parse_qs
            qr_response=client.post("/api/developer/security",json={"command":"enroll","telegram_code":issue_code(folder,102)},headers={"X-Workspace-CSRF":"test-csrf"})
            self.assertEqual(qr_response.status_code,200)
            self.assertIn("no-store",qr_response.headers["Cache-Control"])
            payload=qr_response.get_json()
            with Image.open(io.BytesIO(base64.b64decode(payload["qr_png"]))) as qr:
                self.assertEqual(qr.format,"PNG")
                self.assertEqual(qr.width,qr.height)
            uri=urlsplit(enrollment_uri(payload["secret"],102))
            self.assertEqual(uri.scheme,"otpauth")
            self.assertEqual(parse_qs(uri.query)["secret"],[payload["secret"]])
            self.assertFalse(web_security.enabled(folder,102))
            # Updates reach everyone, and disappear together with their notification.
            made=client.post("/api/dashboard/releases",json={"title":"Faster search","body":"Search is faster now.","version":""},headers=headers)
            self.assertEqual(made.status_code,201)
            bell=client.get("/api/notifications").get_json()["items"]
            self.assertEqual([n["type"] for n in bell if n["kind"]=="issue"],["release_update"])
            path="/api/dashboard/releases/"+str(made.get_json()["id"])
            self.assertEqual(client.delete(path).status_code,403)
            self.assertEqual(client.delete(path,headers=headers).status_code,200)
            self.assertEqual(client.delete(path,headers=headers).status_code,404)
            self.assertEqual([n for n in client.get("/api/notifications").get_json()["items"] if n["kind"]=="issue"],[])
            # Only developers can be given a ticket.
            user_store.add_user(103,"Test Manager","","manager")
            user_store.add_user(104,"Old Admin","","super_admin")
            self.assertEqual([a["id"] for a in client.get("/api/bot/feedback").get_json()["assignees"]],["102"])
            # Knowledge keeps the original of a file, and removes it with the entry.
            upload=lambda data,name: client.post("/api/ai/knowledge/upload",data={"file":(io.BytesIO(data),name)},headers=headers)
            entry=upload(b"part,torque\nwheel nut,475","torque.csv").get_json()
            self.assertEqual(client.get("/api/ai/knowledge/"+entry["id"]+"/file").data,b"part,torque\nwheel nut,475")
            with patch.object(server,"_cf_ai",return_value="Label: 475 lb-ft"):
                picture=io.BytesIO(); Image.new("RGB",(40,20)).save(picture,"PNG")
                shot=upload(picture.getvalue(),"plate.png").get_json()
                self.assertIn("475 lb-ft",shot["content"])
            with patch.object(server,"_cf_ai",return_value="Wheels, torque, Wheels, <b>steer axle</b>"):
                tags=client.post("/api/ai/knowledge/tags",json={"title":"Torque","content":"Wheel nuts 475"},headers=headers).get_json()["tags"]
                self.assertEqual(tags[:2],["wheels","torque"])
            self.assertEqual(upload(b"MZ","tool.exe").status_code,400)
            # An older entry can get its original later.
            old=client.post("/api/ai/knowledge",json={"title":"Old","content":"Imported long ago"},headers=headers).get_json()
            again=client.post("/api/ai/knowledge/"+old["id"]+"/file",data={"file":(io.BytesIO(b"a,b"),"old.csv")},headers=headers)
            self.assertEqual((again.status_code,again.get_json()["content"]),(200,"Imported long ago"))
            self.assertEqual(client.get("/api/ai/knowledge/"+old["id"]+"/file").data,b"a,b")
            self.assertEqual(client.post("/api/ai/knowledge/"+"0"*32+"/file",data={"file":(io.BytesIO(b"a"),"a.csv")},headers=headers).status_code,404)
            # People delete only their own notifications.
            from backend.storage import feedback_store
            feedback_store.notify_feedback_users([102,101],title="Bell",message="Test",feedback_id="fb-bell",kind="issue_reply")
            bell=[n["id"] for n in client.get("/api/notifications").get_json()["items"] if n.get("report_id")=="fb-bell"]
            with server.kurtex_db.read_conn(server.DATA_DIR) as conn:
                theirs=[r["id"] for r in conn.execute("SELECT id FROM notifications WHERE user_key='101' AND data_json LIKE '%fb-bell%'")]
            self.assertEqual((len(bell),len(theirs)),(1,1))
            self.assertEqual(client.post("/api/notifications/delete",json={"ids":[]},headers=headers).status_code,400)
            self.assertEqual(client.post("/api/notifications/delete",json={"ids":bell+theirs},headers=headers).status_code,200)
            self.assertEqual([n for n in client.get("/api/notifications").get_json()["items"] if n.get("report_id")=="fb-bell"],[])
            with server.kurtex_db.read_conn(server.DATA_DIR) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM notifications WHERE id=?",(theirs[0],)).fetchone()[0],1)
            kept=Path(folder)/"ai_knowledge_files"/entry["file"]
            self.assertTrue(kept.is_file())
            self.assertEqual(client.delete("/api/ai/knowledge/"+entry["id"],headers=headers).status_code,200)
            self.assertFalse(kept.exists())
            # Other people's sessions: listed for developers, ended only after a fresh code.
            from backend import web_remember_grants
            def security(**body):
                return client.post("/api/developer/security",json=body,headers={"X-Workspace-CSRF":"test-csrf"})
            theirs=web_security.issue(folder,101,"mobile")
            other=web_security.issue(folder,101,"mobile")
            grant=web_remember_grants.issue(folder,101)
            people={person["id"]:person for person in security(command="people sessions").get_json()["people"]}
            self.assertIn(web_security.digest(theirs),[item["id"] for item in people["101"]["sessions"]])
            self.assertTrue(people["102"]["me"])
            self.assertNotIn(theirs,security(command="people sessions").get_data(as_text=True))
            self.assertEqual(security(command="end person sessions",user_id="101").status_code,403)
            with patch.object(web_security,"enabled",return_value=True):
                with client.session_transaction() as state:
                    state["security_verified_until"]=2**33
                self.assertEqual(security(command="end person sessions",user_id="x").status_code,400)
                self.assertEqual(security(command="end person sessions",user_id="102",session_id=web_security.digest(token)).status_code,400)
                self.assertEqual(security(command="end person sessions",user_id="102",session_id=web_security.digest(theirs)).status_code,404)
                self.assertEqual(security(command="end person sessions",user_id="101",session_id=web_security.digest(theirs)).status_code,200)
                self.assertTrue(web_security.valid(folder,101,other))
                self.assertEqual(security(command="end person sessions",user_id="101",idle_days=0).status_code,400)
                self.assertEqual(security(command="end person sessions",user_id="101",idle_days=7).get_json()["ended"],0)
                self.assertEqual(security(command="end person sessions",user_id="101").status_code,200)
                self.assertFalse(web_security.valid(folder,101,other))
                self.assertFalse(web_remember_grants.active(folder,101,grant))
                self.assertEqual(security(command="end person sessions",user_id="102").status_code,200)
                self.assertTrue(web_security.valid(folder,102,token))
            web_security.revoke(folder,102,web_security.digest(token))
            self.assertEqual(client.get("/api/developer/operations").status_code,401)

            # Exercise the real account-code sign-in and logout after extraction.
            with client.session_transaction() as state:
                state["web_login_csrf"]="login-test-csrf"
            code=issue_code(folder,102)
            denied=client.post("/auth/account-code",data={"code":code,"csrf":"invalid"})
            self.assertEqual(denied.status_code,302)
            self.assertIn("error=invalid",denied.headers["Location"])
            response=client.post("/auth/account-code",data={"code":code,"csrf":"login-test-csrf"})
            self.assertEqual(response.status_code,302)
            with client.session_transaction() as state:
                self.assertEqual(state["user"]["id"],102)
                registered=state["web_session_id"]
            self.assertTrue(web_security.valid(folder,102,registered))
            self.assertEqual(client.get("/logout").status_code,302)
            self.assertFalse(web_security.valid(folder,102,registered))
