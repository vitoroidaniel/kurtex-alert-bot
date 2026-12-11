"""CI-only logical backup/restore of native data written after the fixture import."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid
from urllib.parse import urlsplit,urlunsplit
from psycopg import sql
import psycopg
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.postgres_case_reader import PostgresCaseReader
from backend.infrastructure.validation_probe import settings

def inventory(pg,schemas):
    result={}
    with pg.transaction(read_only=True) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        for schema in schemas:
            tables=conn.execute("SELECT tablename FROM pg_tables WHERE schemaname=%s ORDER BY tablename",(schema,)).fetchall()
            if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s",(schema,)).fetchone():raise RuntimeError("Missing native recovery schema")
            if not tables and not schema.startswith("kurtex_sheets_"):raise RuntimeError("Unexpected empty native recovery schema")
            result[schema]={"schema_present":True,"table_count":len(tables)}
            for table in tables:
                name=table["tablename"];ident=sql.Identifier(schema,name)
                digest=hashlib.sha256();count=0
                for row in conn.execute(sql.SQL('SELECT to_jsonb(t)::text AS value FROM {} t ORDER BY (to_jsonb(t)::text) COLLATE "C"').format(ident)):
                    digest.update(row["value"].encode("utf-8")+b"\n");count+=1
                result[schema+"."+name]={"rows":count,"sha256":digest.hexdigest()}
            for seq in conn.execute("SELECT sequencename FROM pg_sequences WHERE schemaname=%s ORDER BY sequencename",(schema,)):
                name=seq["sequencename"]
                state=conn.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(sql.Identifier(schema,name))).fetchone()
                result[schema+"."+name]={"sequence":dict(state)}
    return result

def verify(app,services,root):
    url,_,_=settings()
    container=os.environ["KURTEX_CI_POSTGRES_CONTAINER"]
    if os.environ.get("GITHUB_ACTIONS")!="true" or os.environ.get("KURTEX_VALIDATION_MODE")!="ci" or not re.fullmatch(r"[a-f0-9]{12,64}",container):
        raise RuntimeError("Restore drill requires disposable CI postgres container")
    parsed=urlsplit(url)
    if parsed.path!="/kurtex_test" or parsed.username!="kurtex_test":
        raise RuntimeError("Unexpected CI source")
    suffix=services.import_id
    if not re.fullmatch(r"[a-f0-9]{32}",suffix):raise ValueError("Invalid fixture import")
    schemas=["kurtex_"+domain+"_"+suffix for domain in ("domain","core","security","aux","sheets","ai")]
    pg=services.cases.pg
    expected=inventory(pg,schemas)
    cid="cross-service-report"
    original=services.cases.get(cid)
    assert original and original["issue_text"]=="Fixture repair"
    target="kurtex_restore_"+uuid.uuid4().hex
    target_url=urlunsplit(parsed._replace(path="/"+target))
    archive=Path(root)/"native-recovery.dump"
    started=time.monotonic()
    args=["docker","exec",container,"pg_dump","-U","kurtex_test","-d","kurtex_test","--format=custom","--no-owner","--no-privileges"]
    for schema in schemas:args+=["--schema",schema]
    with archive.open("xb") as stream:
        subprocess.run(args,stdout=stream,stderr=subprocess.PIPE,check=True,timeout=90)
    backup_ms=round((time.monotonic()-started)*1000,2)
    digest=hashlib.sha256(archive.read_bytes()).hexdigest()
    with psycopg.connect(url,autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target)))
        try:
            started=time.monotonic()
            with archive.open("rb") as stream:
                subprocess.run(["docker","exec","-i",container,"pg_restore","-U","kurtex_test","-d",target,"--exit-on-error","--no-owner","--no-privileges","--single-transaction"],stdin=stream,stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True,timeout=90)
            with Postgres(target_url) as restored:
                actual=inventory(restored,schemas)
                assert actual==expected,"Restored native table or sequence mismatch"
                reader=PostgresCaseReader(restored,schemas[0])
                assert reader.get(cid)==original,"Post-import report changed"
            restore_ms=round((time.monotonic()-started)*1000,2)
            assert inventory(pg,schemas)==expected,"Source changed during frozen fixture backup"
            print("[NATIVE LOGICAL RESTORE] "+json.dumps({"schemas":len(schemas),"empty_fixture_schemas":sum(x.get("table_count")==0 for x in expected.values()),"tables":sum("rows" in x for x in expected.values()),
                "rows":sum(x.get("rows",0) for x in expected.values()),"sequences":sum("sequence" in x for x in expected.values()),
                "exact_rows_and_sequences":True,"post_import_report_preserved":True,"source_unchanged":True,
                "archive_bytes":archive.stat().st_size,"archive_sha256":digest,"backup_ms":backup_ms,"restore_verify_ms":restore_ms,
                "scope":"frozen synthetic database; Sheets schema empty in composed fixture; logical restore, not live PITR or production RPO"},sort_keys=True),flush=True)
        finally:admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target)))

if __name__=="__main__":
    from backend.infrastructure.workspace_http_rehearsal import run
    run(verify)
