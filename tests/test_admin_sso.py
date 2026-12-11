import hashlib,base64,os,tempfile,unittest
from urllib.parse import urlsplit,parse_qs
from unittest.mock import patch

class AdminSSO(unittest.TestCase):
    def test_admin_role_pkce_and_replay(self):
        from flask import Flask
        from backend import web_sso
        from backend.storage import web_security
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,{"ADMIN_PUBLIC_URL":"https://admin.example.test","DATA_DIR":folder}):
            app=Flask(__name__)
            app.secret_key="synthetic-test-only"
            web_security.initialize(folder)
            complete=web_sso.register_web_sso(app,folder,lambda:["ai_knowledge"])
            app.add_url_rule("/fixture-complete",view_func=lambda:complete(42))
            client=app.test_client()
            state="s"*32;verifier="v"*48
            challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            def exchange_body():
                self.assertEqual(client.get("/auth/web/start",query_string={"client":"admin","state":state,"challenge":challenge}).status_code,302)
                target=urlsplit(client.get("/fixture-complete").location)
                self.assertEqual(target.netloc,"admin.example.test")
                self.assertEqual(target.path,"/auth/complete")
                return {"client":"admin","state":state,"verifier":verifier,"code":parse_qs(target.query)["code"][0]}
            for role in ("agent","manager"):
                body=exchange_body()
                with patch("backend.storage.user_store.get_user",return_value={"name":"Synthetic","role":role}):
                    self.assertEqual(client.post("/api/web/exchange",json=body).status_code,403)
            body=exchange_body()
            with patch("backend.storage.user_store.get_user",return_value={"name":"Synthetic","role":"developer"}):
                self.assertEqual(client.post("/api/web/exchange",json=dict(body,verifier="x"*48)).status_code,403)
                result=client.post("/api/web/exchange",json=body)
                self.assertEqual(result.status_code,200)
                data=app.session_interface.get_signing_serializer(app).loads(result.get_json()["session_cookie"])
                self.assertEqual(data["user"]["role"],"developer")
                self.assertTrue(web_security.valid(folder,42,data["web_session_id"]))
                self.assertEqual(client.post("/api/web/exchange",json=body).status_code,401)
