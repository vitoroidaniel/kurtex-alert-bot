import hashlib
import base64
import os
import tempfile
import unittest
from urllib.parse import urlsplit,parse_qs
from unittest.mock import patch

class LiveBoardSSO(unittest.TestCase):
    def test_explicit_origin_pkce_and_replay(self):
        from flask import Flask
        from backend import web_sso
        from backend.storage import web_security
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,{"LIVE_BOARD_PUBLIC_URL":"https://board.example.test","DESKTOP_PUBLIC_URL":"https://desktop.example.test","DATA_DIR":folder}):
            app=Flask(__name__)
            app.secret_key="synthetic-not-production"
            web_security.initialize(folder)
            complete=web_sso.register_web_sso(app,folder,lambda:["cases"])
            app.add_url_rule("/fixture-complete",view_func=lambda:complete(42))
            client=app.test_client()
            state="s"*24;verifier="v"*48
            challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            params={"client":"live-board","state":state,"challenge":challenge}
            with patch.dict(os.environ,{"LIVE_BOARD_PUBLIC_URL":""}):
                self.assertEqual(client.get("/auth/web/start",query_string=params).status_code,503)
            self.assertEqual(client.get("/auth/web/start",query_string=params).status_code,302)
            parent=web_security.issue(folder,42,"backend")
            with client.session_transaction() as current:
                current["user"]={"id":42}
                current["web_session_id"]=parent
            result=client.get("/fixture-complete")
            target=urlsplit(result.headers["Location"])
            self.assertEqual(target.netloc,"board.example.test")
            self.assertEqual(target.path,"/auth/complete")
            code=parse_qs(target.query)["code"][0]
            body={"client":"live-board","state":state,"verifier":verifier,"code":code}
            with patch("backend.storage.user_store.get_user",return_value={"name":"Synthetic","role":"agent"}):
                self.assertEqual(client.post("/api/web/exchange",json=dict(body,client="desktop")).status_code,403)
                response=client.post("/api/web/exchange",json=body)
                self.assertEqual(response.status_code,200)
                data=app.session_interface.get_signing_serializer(app).loads(response.get_json()["session_cookie"])
                self.assertTrue(web_security.valid(folder,42,data["web_session_id"]))
                self.assertEqual(client.post("/api/web/exchange",json=body).status_code,401)
                self.assertEqual(client.post("/api/web/exchange",json=[]).status_code,400)
                # Existing central session issues a fresh SSO code without a picker.
                auto=client.get("/auth/web/start",query_string=params)
                auto_target=urlsplit(auto.location)
                self.assertEqual(auto_target.netloc,"board.example.test")
                late=dict(body,code=parse_qs(auto_target.query)["code"][0])
                web_security.revoke(folder,42,web_security.digest(parent))
                self.assertFalse(web_security.valid(folder,42,data["web_session_id"]))
                self.assertEqual(client.post("/api/web/exchange",json=late).status_code,401)
