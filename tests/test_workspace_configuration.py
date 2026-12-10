"""Workspace configuration authorization and route compatibility."""
from flask import Flask, jsonify
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from api.routes import workspace_configuration

class WorkspaceConfigurationTests(unittest.TestCase):
    def test_permissions_and_order_contract(self):
        with TemporaryDirectory() as root:
            app=Flask(__name__)
            app.testing=True
            actor={"id":1,"role":"agent"}
            state={"authorized":False}
            def auth():
                return (actor,None) if state["authorized"] else (None,(jsonify(error="denied"),401))
            workspace_configuration.register(app,lambda:Path(root),auth,auth)
            c=app.test_client()
            self.assertEqual(c.get("/api/workspace/order").status_code,401)
            state["authorized"]=True
            self.assertEqual(c.get("/api/workspace/order").status_code,200)
            self.assertEqual(c.post("/api/workspace/order/reset").status_code,403)
            self.assertEqual(c.post("/api/workspace/board/clear",json={"confirm":True}).status_code,403)
            self.assertEqual(c.post("/api/workspace/lanes",json={"name":"QA"}).status_code,403)
            actor["role"]="developer"
            self.assertEqual(c.post("/api/workspace/board/clear",json={}).status_code,400)
            self.assertEqual(c.post("/api/workspace/board/close-all",json={}).status_code,400)

if __name__=="__main__":
    unittest.main()
