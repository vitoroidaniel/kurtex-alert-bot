"""Prepare dedicated NOLOGIN permission groups in a new final database.
Operator creates separately managed login roles and grants exactly one group.
No credentials, role activation, public routing, or acceptance flag changes.
"""
import argparse
import json
import os
import re
from urllib.parse import urlsplit
from psycopg import sql
from backend.infrastructure.postgres import Postgres
IDENT=re.compile(r"[a-f0-9]{32}")
DOMAINS=("domain","core","security","aux","sheets","ai","push")
GROUPS=("api","telegram","worker","mobile")
# Protect migration receipts even inside otherwise writable native domains.
PROTECTED={"telegram_session_import","import_receipt","schema_version"}
# The checkpoint of the knowledge worker, and what publishing a planned release post changes.
WORKER_CORE_WRITES={"meta","dashboard_release_plans","dashboard_release_notes","bot_feedback","notifications"}
DML=sql.SQL("SELECT, INSERT, UPDATE, DELETE")

def group_names(ident):
    if not IDENT.fullmatch(ident or ""):raise ValueError("Exact import required")
    return {k:"kurtex_"+k+"_"+ident for k in GROUPS}

def allows(kind,domain):
    """The API covers all business domains, the bot only its business, roster and
    auth/session domains. The worker reads case/core data and writes the derived
    AI and parts domains, its checkpoint and planned release posts."""
    return ((kind=="api" and domain in ("domain","core","security","aux","sheets","ai")) or (kind=="telegram" and domain in ("domain","core","aux"))
            or (kind=="worker" and domain in ("domain","core","aux","ai","queue")) or (kind=="mobile" and domain=="push"))

def writes(kind,domain,table):
    if not allows(kind,domain) or table in PROTECTED:return False
    if kind!="worker":return True
    return domain!="domain" and (domain!="core" or table in WORKER_CORE_WRITES)

def grant(c,groups,schemas):
    """Exact rights of every group on every table; returns how many tables each domain has."""
    counts={}
    for domain,schema in schemas.items():
        tables=c.execute("SELECT tablename FROM pg_tables WHERE schemaname=%s ORDER BY tablename",(schema,)).fetchall()
        if not tables:raise RuntimeError("Missing populated native schema: "+domain)
        c.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(sql.Identifier(schema)))
        c.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM PUBLIC").format(sql.Identifier(schema)))
        c.execute(sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM PUBLIC").format(sql.Identifier(schema)))
        counts[domain]=len(tables)
        # A sequence belongs to the table whose rows it numbers.
        owned=c.execute("""SELECT t.relname AS tablename,s.relname AS sequence FROM pg_depend d
            JOIN pg_class s ON s.oid=d.objid AND s.relkind='S' JOIN pg_class t ON t.oid=d.refobjid
            JOIN pg_namespace n ON n.oid=s.relnamespace
            WHERE n.nspname=%s AND d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a','i')""",(schema,)).fetchall()
        for kind,name in groups.items():
            allowed=allows(kind,domain)
            if not allowed and domain!="push":continue
            role=sql.Identifier(name)
            c.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema),role))
            for row in tables:
                table=row["tablename"]
                if not allowed and table!="import_receipt":continue
                privilege=DML if writes(kind,domain,table) else sql.SQL("SELECT")
                c.execute(sql.SQL("GRANT {} ON {} TO {}").format(privilege,sql.Identifier(schema,table),role))
            if allowed and not (kind=="worker" and domain in ("domain","core")):
                c.execute(sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}").format(sql.Identifier(schema),role))
            elif allowed:
                for row in owned:
                    if writes(kind,domain,row["tablename"]):
                        c.execute(sql.SQL("GRANT USAGE, SELECT ON SEQUENCE {} TO {}").format(sql.Identifier(schema,row["sequence"]),role))
    return counts

def provision(pg,ident,manifest,*,ci=False):
    groups=group_names(ident)
    if not re.fullmatch(r"[a-f0-9]{64}",manifest or ""):raise ValueError("Exact manifest required")
    expected=("kurtex_cutover_test_" if ci else "kurtex_live_")+ident
    if ci and os.getenv("GITHUB_ACTIONS")!="true":raise RuntimeError("CI only")
    schemas={k:"kurtex_"+k+"_"+ident for k in DOMAINS}
    schemas["queue"]="kurtex_runtime_jobs_v1"
    with pg.transaction() as c:
        # The import leaves the new database read-only by default; this step is one of the few that may write.
        c.execute("SET TRANSACTION READ WRITE")
        if c.execute("SELECT current_database() AS name").fetchone()["name"]!=expected:raise RuntimeError("New final database required")
        receipt=c.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1 FOR UPDATE").fetchone()
        evidence=receipt["report"] if receipt else {}
        if evidence.get("database")!=expected or evidence.get("import_id")!=ident or evidence.get("manifest_sha256")!=manifest or evidence.get("exact_rows_verified") is not True or evidence.get("write_frozen") is not True or evidence.get("application_ready") is not False:
            raise RuntimeError("Unactivated verified import required")
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("release-roles:"+ident,))
        for name in groups.values():
            if c.execute("SELECT 1 FROM pg_roles WHERE rolname=%s",(name,)).fetchone():raise RuntimeError("Existing permission group; review manually")
            c.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION").format(sql.Identifier(name)))
        c.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(expected)))
        c.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        c.execute("REVOKE ALL ON public.kurtex_candidate_evidence,public.snapshot_rows,public.snapshot_tables FROM PUBLIC")
        for name in groups.values():
            role=sql.Identifier(name)
            c.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(expected),role))
            c.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
            c.execute(sql.SQL("GRANT SELECT ON public.kurtex_candidate_evidence TO {}").format(role))
        counts=grant(c,groups,schemas)
        # No group can access archived source rows or update acceptance evidence.
        for name in groups.values():
            row=c.execute("""SELECT has_table_privilege(%s,'public.kurtex_candidate_evidence','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') OR
                has_table_privilege(%s,'public.snapshot_rows','SELECT') OR
                has_database_privilege(%s,current_database(),'CREATE') OR
                has_schema_privilege(%s,'public','CREATE') AS unsafe""",(name,name,name,name)).fetchone()
            if row["unsafe"]:raise RuntimeError("Unsafe inherited privileges")
        return {"groups":groups,"table_counts":counts,"login_roles_created":False,"application_ready":False,"scope":"permission groups only; operator-managed login identities and actual runtime parity required"}

def main():
    if os.getenv("KURTEX_RUNTIME")!="release-role-provision" or os.getenv("KURTEX_MAINTENANCE_MODE")!="on":raise RuntimeError("Dedicated operator role required")
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--import-id",required=True);p.add_argument("--manifest",required=True);a=p.parse_args()
    url=os.environ["KURTEX_ROLE_ADMIN_URL"]
    if urlsplit(url).path!="/kurtex_live_"+a.import_id:raise RuntimeError("Exact final target required")
    with Postgres(url,private_only=True,min_size=1,max_size=1) as pg:
        result=provision(pg,a.import_id,a.manifest)
    print("[RELEASE ROLES] "+json.dumps(result,sort_keys=True))

if __name__=="__main__":main()
