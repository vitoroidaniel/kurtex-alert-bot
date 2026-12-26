"""Record what an operator verified on the final database, one check at a time.

This tool decides nothing: a check is stored only with the operator's reference
to where the result is written down. What can be read from the database itself
(the push receipt, the API contracts, the permission groups) is read, not
claimed. The facts of the import are never changed here. `activate` opens the
database for writes and is possible only when every check is recorded.
"""
import argparse
from datetime import datetime,timezone
import json
import os
import re
import secrets
from urllib.parse import urlsplit

from psycopg import sql

from backend.infrastructure.native_release_gate import CHECKS
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.release_roles import group_names

FROM_IMPORT=("write_frozen","exact_rows_verified","financial_cents_match")
VERIFIED=("external_attachments_verified","client_integration_verified","backup_restore_verified",
          "post_cutover_recovery_verified","runtime_providers_verified")
CONTRACTS="api_contracts_verified"
PUSH="mobile_push_imported"
READY="application_ready"
assert {*FROM_IMPORT,*VERIFIED,CONTRACTS,PUSH,READY}==set(CHECKS)


def api_writes(pg,ident):
    """The writing routes of this release, from the application itself. The database stays read-only meanwhile."""
    from flask import jsonify
    from api.native_app import _create_app
    from backend.core.role_policy import ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES
    from backend.infrastructure.api_route_inventory import inventory
    from backend.infrastructure.native_services import NativeServices
    services=NativeServices._compose(pg,ident,None,ROLE_PERMISSION_DEFAULTS,ROLE_PERMISSION_PAGES,None)
    app=_create_app(services,session_secret=secrets.token_urlsafe(32),login=("0:ROUTES_ONLY",lambda **values:jsonify(values)))
    found=inventory(app)
    if found["missing"] or found["dynamic_declarations_skipped"]:raise RuntimeError("Routes of the old application are missing: "+", ".join(found["missing"]))
    return sorted({(method,rule.endpoint) for rule in app.url_map.iter_rules() for method in rule.methods if method in ("POST","PUT","PATCH","DELETE")})


class Evidence:
    def __init__(self,pg,ident,manifest,release_sha):
        for value,size in ((ident,32),(manifest,64),(release_sha,40)):
            if not re.fullmatch("[a-f0-9]{%d}"%size,value or ""):raise ValueError("Exact import, manifest and release required")
        self.pg,self.ident,self.manifest,self.release=pg,ident,manifest,release_sha

    def _load(self,conn,*,lock=False):
        name=conn.execute("SELECT current_database() AS name").fetchone()["name"]
        row=conn.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1"+(" FOR UPDATE" if lock else "")).fetchone()
        report=row["report"] if row else {}
        if (name!="kurtex_live_"+self.ident or report.get("database")!=name or report.get("import_id")!=self.ident
                or report.get("manifest_sha256")!=self.manifest or report.get("release_sha")!=self.release):
            raise RuntimeError("This database is not the import that you named")
        if any(report.get(key) is not True for key in FROM_IMPORT):raise RuntimeError("The import itself is not verified; import again")
        return report

    def _store(self,key,reference,change=None):
        reference=str(reference or "").strip()
        if len(reference)<8:raise ValueError("Name where the result is written down")
        with self.pg.transaction() as conn:
            conn.execute("SET TRANSACTION READ WRITE")
            report=self._load(conn,lock=True)
            if report.get(READY) is True:raise RuntimeError("This release is already active; withdraw a check first")
            if change:change(conn,report)
            report[key]=True
            who=conn.execute("SELECT session_user::text AS name").fetchone()["name"]
            report.setdefault("evidence",{})[key]={"reference":reference,"recorded_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),"recorded_by":who}
            conn.execute("UPDATE public.kurtex_candidate_evidence SET report=%s::jsonb WHERE id=1",(json.dumps(report),))
        return self.status()

    def status(self):
        with self.pg.transaction(read_only=True) as conn:report=self._load(conn)
        return {"open":[key for key in CHECKS if report.get(key) is not True],"evidence":report.get("evidence",{}),
                "api_writes":len(report.get("verified_api_writes") or [])}

    def record(self,check,reference):
        if check not in VERIFIED:raise ValueError("Unknown check: "+str(check))
        return self._store(check,reference)

    def contracts(self,reference):
        writes=api_writes(self.pg,self.ident)
        return self._store(CONTRACTS,reference,lambda conn,report:report.update(verified_api_writes=[list(pair) for pair in writes]))

    def push(self,reference):
        def check(conn,report):
            table=sql.Identifier("kurtex_push_"+self.ident,"import_receipt")
            if conn.execute("SELECT to_regclass(%s) AS found",(table.as_string(conn),)).fetchone()["found"] is None:raise RuntimeError("The mobile push data is not imported yet")
            row=conn.execute(sql.SQL("SELECT source_sha256,manifest_sha256,report FROM {} WHERE id=1").format(table)).fetchone()
            if (not row or row["source_sha256"]!=report.get("mobile_push_snapshot_sha256") or row["manifest_sha256"]!=self.manifest
                    or row["report"].get("exact_rows_verified") is not True or row["report"].get("source_unchanged") is not True):
                raise RuntimeError("The mobile push import belongs to another copy")
        return self._store(PUSH,reference,check)

    def activate(self,reference):
        def open_database(conn,report):
            missing=[key for key in CHECKS if key!=READY and report.get(key) is not True]
            if missing or not report.get("verified_api_writes"):raise RuntimeError("Not verified yet: "+", ".join(missing or ["verified_api_writes"]))
            for name in group_names(self.ident).values():
                if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s",(name,)).fetchone():raise RuntimeError("Missing permission group: "+name)
            conn.execute(sql.SQL("ALTER DATABASE {} SET default_transaction_read_only TO off").format(sql.Identifier("kurtex_live_"+self.ident)))
        return self._store(READY,reference,open_database)

    def withdraw(self,check,reference):
        """Take a check back, for example after a failed test. The services then refuse to start; data is not touched."""
        if check not in (*VERIFIED,CONTRACTS,PUSH,READY):raise ValueError("Unknown check: "+str(check))
        if len(str(reference or "").strip())<8:raise ValueError("Name where the reason is written down")
        with self.pg.transaction() as conn:
            conn.execute("SET TRANSACTION READ WRITE")
            report=self._load(conn,lock=True)
            report[check]=report[READY]=False
            report.setdefault("withdrawn",[]).append({"check":check,"reference":reference.strip(),"at":datetime.now(timezone.utc).isoformat(timespec="seconds")})
            conn.execute("UPDATE public.kurtex_candidate_evidence SET report=%s::jsonb WHERE id=1",(json.dumps(report),))
        return self.status()


def main():
    if os.getenv("KURTEX_RUNTIME")!="release-evidence" or any(os.getenv(key) for key in ("BOT_TOKEN","DATABASE_URL","KURTEX_DATABASE_URL")):
        raise RuntimeError("Dedicated operator role required; no application credentials")
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--import-id",required=True);p.add_argument("--manifest",required=True);p.add_argument("--release-sha",required=True)
    commands=p.add_subparsers(dest="command",required=True)
    commands.add_parser("status")
    for name in ("record","withdraw"):
        command=commands.add_parser(name);command.add_argument("check");command.add_argument("--reference",required=True)
    for name in ("contracts","push","activate"):commands.add_parser(name).add_argument("--reference",required=True)
    a=p.parse_args()
    url=os.environ["KURTEX_ROLE_ADMIN_URL"]
    if urlsplit(url).path!="/kurtex_live_"+a.import_id:raise RuntimeError("Exact final target required")
    with Postgres(url,private_only=True,min_size=1,max_size=2) as pg:
        evidence=Evidence(pg,a.import_id,a.manifest,a.release_sha)
        if a.command=="status":result=evidence.status()
        elif a.command in ("record","withdraw"):result=getattr(evidence,a.command)(a.check,a.reference)
        else:result=getattr(evidence,a.command)(a.reference)
    print("[RELEASE EVIDENCE] "+json.dumps(result,sort_keys=True),flush=True)


if __name__=="__main__":main()
