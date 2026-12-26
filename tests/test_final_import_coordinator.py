import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import psycopg
from backend.infrastructure.final_import_coordinator import inspect_bundle,fresh_database,REQUIRED_FILES

class FinalImportTests(unittest.TestCase):
    def test_bundle_binding_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/"mobile").mkdir()
            members={}
            for name in REQUIRED_FILES:
                if name=="freeze-receipt.json":continue
                path=root/name;path.write_bytes(b"fixture")
                members[name]=hashlib.sha256(path.read_bytes()).hexdigest()
            receipt={"import_id":"a"*32,"database_manifest_sha256":members["database-manifest.json"],"volume_inventory_sha256":members["volume-inventory.json"],"writer_shutdown_confirmed":True,"stable_inventory_confirmed":True,"old_deployments_drained":True,"operator_review_reference":"fixture"}
            (root/"freeze-receipt.json").write_text(json.dumps(receipt));members["freeze-receipt.json"]=hashlib.sha256((root/"freeze-receipt.json").read_bytes()).hexdigest()
            path=root/"cutover-bundle.json";path.write_text(json.dumps({"format":1,"import_id":"a"*32,"release_sha":"b"*40,"members":members}))
            digest=hashlib.sha256(path.read_bytes()).hexdigest()
            with patch("backend.infrastructure.final_import_coordinator.inventory",return_value={"fixture":True}),patch("backend.infrastructure.final_import_coordinator.preflight"):
                self.assertEqual(inspect_bundle(root,digest)[0]["import_id"],"a"*32)
                (root/"mobile/kurtex_push.sqlite3").write_bytes(b"changed")
                with self.assertRaises(ValueError):inspect_bundle(root,digest)
    def test_new_database_only_and_cleanup(self):
        if os.getenv("GITHUB_ACTIONS")!="true":self.skipTest("CI only")
        import uuid
        url=os.environ["VALIDATION_DATABASE_URL"];ident=uuid.uuid4().hex
        with fresh_database(url,ident,ci=True) as (name,conn):
            self.assertEqual(conn.execute("SELECT current_database()").fetchone()[0],name)
            with self.assertRaises(psycopg.errors.DuplicateDatabase):
                with fresh_database(url,ident,ci=True):pass
            conn.execute("CREATE TABLE synthetic(id integer)")
        with psycopg.connect(url) as db:self.assertIsNone(db.execute("SELECT 1 FROM pg_database WHERE datname=%s",(name,)).fetchone())
        with self.assertRaises(RuntimeError):
            with fresh_database(url,ident,ci=False):pass
