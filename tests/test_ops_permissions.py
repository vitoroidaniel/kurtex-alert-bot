"""Isolated Flask integration check; no production credentials or network calls."""
import io
import os
from pathlib import Path
import tempfile
import unittest

class OpsPermissions(unittest.TestCase):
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
            login(101,"developer")  # forged/stale role must not elevate live agent
            self.assertEqual(client.get("/api/developer/operations").status_code,403)
            self.assertEqual(client.post("/api/developer/security",json={"command":"status"},headers={"X-Workspace-CSRF":"test-csrf"}).status_code,403)
            token=login(102,"developer")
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
            web_security.revoke(folder,102,web_security.digest(token))
            self.assertEqual(client.get("/api/developer/operations").status_code,401)
