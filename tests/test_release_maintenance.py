import os
import unittest
from unittest.mock import patch
from flask import Flask, jsonify
from backend.infrastructure.maintenance import active,register_api_gate,require_writers_enabled
class MaintenanceTests(unittest.TestCase):
    def fixture(self,mode):
        app=Flask(__name__);calls=[]
        with patch.dict(os.environ,{"KURTEX_MAINTENANCE_MODE":mode}):register_api_gate(app)
        @app.route("/api/cases",methods=["GET","POST","DELETE","PATCH","PUT"])
        def write():calls.append("called");return jsonify(ok=True)
        @app.get("/auth/logout")
        def logout():calls.append("logout");return jsonify(ok=True)
        @app.get("/health/ready")
        def ready():return jsonify(ready=True)
        return app.test_client(),calls
    def test_freeze_all_methods_and_get_side_effects(self):
        c,calls=self.fixture("on")
        for method in ("GET","POST","DELETE","PATCH","PUT","HEAD","OPTIONS"):
            r=c.open("/api/cases",method=method)
            self.assertEqual(r.status_code,503)
            self.assertEqual(r.headers["Retry-After"],"30")
            self.assertIn("no-store",r.headers["Cache-Control"])
        self.assertEqual(c.get("/auth/logout").status_code,503)
        self.assertEqual(c.get("/health/ready").status_code,503)
        self.assertEqual(c.get("/health/live").status_code,200)
        self.assertTrue(c.get("/health/maintenance").json["active"])
        self.assertEqual(calls,[])
    def test_normal(self):
        c,calls=self.fixture("off")
        self.assertFalse(c.get("/health/maintenance").json["active"])
        self.assertEqual(c.post("/api/cases").status_code,200)
        self.assertEqual(calls,["called"])
    def test_startup_guards(self):
        for mode in ("on","invalid"):
            with patch.dict(os.environ,{"KURTEX_MAINTENANCE_MODE":mode}):
                with self.assertRaises(RuntimeError):require_writers_enabled()
        with patch.dict(os.environ,{"KURTEX_MAINTENANCE_MODE":"off"}):require_writers_enabled()
