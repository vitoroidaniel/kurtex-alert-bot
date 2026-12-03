import unittest
from unittest.mock import patch

from flask import Flask, jsonify
from api.runtime import RuntimeSettings, register_runtime
from api.routes.catalog import register_catalog_routes

PG_ENV = {
    "KURTEX_CORE_STORAGE": "postgres", "KURTEX_AUX_STORAGE": "postgres",
    "KURTEX_RUNTIME_DATABASE_URL": "postgresql://fixture",
    "KURTEX_PARTS_DATABASE_URL": "postgresql://fixture",
}

class RuntimeTests(unittest.TestCase):
    def test_settings_and_single_worker(self):
        settings=RuntimeSettings.from_env({**PG_ENV,"PORT":"9000","KURTEX_API_THREADS":"16"})
        self.assertTrue(settings.postgres_only)
        self.assertEqual(settings.port,9000)
        cmd=settings.gunicorn_command()
        self.assertEqual(cmd[cmd.index("--workers")+1],"1")
        self.assertEqual(cmd[cmd.index("--threads")+1],"16")

    def test_postgres_configuration_fails_closed(self):
        for key in ("KURTEX_AUX_STORAGE","KURTEX_RUNTIME_DATABASE_URL","KURTEX_PARTS_DATABASE_URL"):
            with self.subTest(key=key),self.assertRaises(RuntimeError):
                RuntimeSettings.from_env({**PG_ENV,key:""})
        with self.assertRaises(RuntimeError):
            RuntimeSettings.from_env({**PG_ENV,"KURTEX_API_THREADS":"999"})

    def test_health_readiness_and_request_id(self):
        app=Flask(__name__)
        settings=RuntimeSettings.from_env(PG_ENV)
        register_runtime(app,settings,readiness=lambda _:False)
        @app.get("/api/sample")
        def sample():
            return jsonify(ok=True)
        client=app.test_client()
        self.assertEqual(client.get("/health").status_code,200)
        self.assertEqual(client.get("/ready").status_code,503)
        a,b=client.get("/api/sample"),client.get("/api/sample")
        self.assertEqual(a.status_code,200)
        self.assertEqual(len(a.headers["X-Request-ID"]),32)
        self.assertNotEqual(a.headers["X-Request-ID"],b.headers["X-Request-ID"])
        self.assertIn("kurtex;dur=",a.headers["Server-Timing"])

    def test_readiness_success_and_exception(self):
        for ready,expected in ((True,200),(None,503)):
            app=Flask(__name__)
            def check(_):
                if ready is None:
                    raise RuntimeError("private database detail")
                return ready
            register_runtime(app,RuntimeSettings.from_env(PG_ENV),readiness=check)
            result=app.test_client().get("/ready")
            self.assertEqual(result.status_code,expected)
            self.assertNotIn("private",result.get_data(as_text=True))


class CatalogContractTests(unittest.TestCase):
    def setUp(self):
        self.app=Flask(__name__)
        self.app.secret_key="test-only"
        register_catalog_routes(self.app,website_role=lambda role:role,
                                load_role_permissions=lambda:{"agent":["cases"],"developer":["cases"]},
                                logger=self.app.logger)
        self.client=self.app.test_client()

    def test_existing_routes_require_authentication(self):
        for url in ("/api/smart-lists","/api/smart-lists/example",
                    "/api/smart-lists/history","/api/parts/catalog"):
            self.assertEqual(self.client.get(url).status_code,401)

    def test_write_csrf_and_manager_checks(self):
        with self.client.session_transaction() as s:
            s["user"]={"id":1}
            s["workspace_csrf"]="fixture"
        with patch("backend.storage.user_store.get_user",return_value={"role":"agent"}):
            self.assertEqual(self.client.post("/api/smart-lists",json={}).status_code,403)
            self.assertEqual(self.client.post("/api/smart-lists",json={},
                headers={"X-Workspace-CSRF":"fixture"}).status_code,403)

    def test_read_contract_preserved(self):
        with self.client.session_transaction() as s:
            s["user"]={"id":1}
        with patch("backend.storage.user_store.get_user",return_value={"role":"agent"}),patch(
                "backend.storage.smart_lists_store.list_all",return_value=[]):
            self.assertEqual(self.client.get("/api/smart-lists").get_json(),
                             {"lists":[],"can_manage":False})
