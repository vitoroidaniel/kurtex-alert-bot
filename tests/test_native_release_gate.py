"""Release gate rejects previews, mismatched evidence and incomplete acceptance."""
import unittest
from contextlib import contextmanager
from backend.infrastructure.native_release_gate import verify_release,CHECKS

IMPORT="a"*32
MANIFEST="b"*64
RELEASE="c"*40
class Result:
    def __init__(self,row): self.row=row
    def fetchone(self): return self.row
class PG:
    def __init__(self,report,name=None,read_only="off",unsafe=False,push_sha="d"*64):
        self.report=report;self.name=name or "kurtex_live_"+IMPORT;self.read_only=read_only;self.unsafe=unsafe;self.push_sha=push_sha
    @contextmanager
    def transaction(self,read_only=False):
        assert read_only
        yield self
    def execute(self,query,params=None):
        if not isinstance(query,str):return Result({"source_sha256":self.push_sha,"manifest_sha256":MANIFEST,"report":{"exact_rows_verified":True,"source_unchanged":True}})
        if "has_table_privilege" in query:return Result({"unsafe":self.unsafe})
        if "current_database()" in query:return Result({"name":self.name})
        if "candidate_evidence" in query:return Result({"report":self.report})
        if "default_transaction_read_only" in query:return Result({"default_transaction_read_only":self.read_only})
        if "pg_namespace" in query:return Result({"exists":True})
        raise AssertionError(query)
def evidence():
    return dict(database="kurtex_live_"+IMPORT,import_id=IMPORT,manifest_sha256=MANIFEST,release_sha=RELEASE,
                mobile_push_snapshot_sha256="d"*64,verified_api_writes=[["POST","fixture"]],**{key:True for key in CHECKS})
class ReleaseGateTests(unittest.TestCase):
    def test_valid_fixture(self):
        self.assertEqual(verify_release(PG(evidence()),IMPORT,MANIFEST,RELEASE),{("POST","fixture")})
    def test_preview_rejected(self):
        with self.assertRaises(RuntimeError):verify_release(PG(evidence(),name="kurtex_rehearsal_"+IMPORT),IMPORT,MANIFEST,RELEASE)
    def test_each_missing_gate(self):
        for key in CHECKS:
            with self.subTest(key=key):
                report=evidence();report[key]=False
                with self.assertRaises(RuntimeError):verify_release(PG(report),IMPORT,MANIFEST,RELEASE)
    def test_wrong_sha(self):
        with self.assertRaises(RuntimeError):verify_release(PG(evidence()),IMPORT,MANIFEST,"d"*40)
    def test_readonly_rejected(self):
        with self.assertRaises(RuntimeError):verify_release(PG(evidence(),read_only="on"),IMPORT,MANIFEST,RELEASE)
    def test_missing_verified_writes(self):
        report=evidence();report["verified_api_writes"]=[]
        with self.assertRaises(RuntimeError):verify_release(PG(report),IMPORT,MANIFEST,RELEASE)
    def test_runtime_evidence_writer_rejected(self):
        with self.assertRaises(RuntimeError):verify_release(PG(evidence(),unsafe=True),IMPORT,MANIFEST,RELEASE)
    def test_push_receipt_mismatch(self):
        with self.assertRaises(RuntimeError):verify_release(PG(evidence(),push_sha="e"*64),IMPORT,MANIFEST,RELEASE)
