"""Phase 2 recovery checks and conservative residual fixture removal.

Only runs on the isolated staging service. Every modified table is exported to
private object storage, downloaded, restored into temporary PostgreSQL tables
and reconciled before deletion. This is a scoped logical data restore, not a
full PostgreSQL cluster/attachment disaster recovery drill.
"""
from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import uuid
from psycopg import sql
from psycopg.types.json import Jsonb
from backend.storage.postgres_runtime import pool
from backend.storage.object_rehearsal import client,fingerprint as file_digest
from scripts.postgres_rehearsal import fingerprint
from scripts.v2_restore_verify import report

SCHEMAS=("kurtex_core","kurtex_lists","kurtex_ai_chats","kurtex_learning","kurtex_knowledge","kurtex_runtime","kurtex_ai_budget")
CASE_ID=re.compile(r"stg-(?:load-v1|capacity-v2)-[0-9]+\Z")
DATASETS={"staging-load-v1","staging-capacity-v2"}
LIST_NAMES={"SIM Load Test 1","SIM Load Test 2","SIM Load Test 3"}
CHAT_TITLE=re.compile(r"SIM workload [0-9a-f]{10}\Z")
BASE=2**52+1000

def fixture_case(cid,payload):
    data=json.loads(payload)
    return bool(CASE_ID.fullmatch(cid) and data.get("id")==cid and data.get("synthetic_dataset") in DATASETS)

def fixture_user(uid,extra):
    return BASE<=uid<BASE+1000 and json.loads(extra or "{}").get("synthetic_staging") is True

def guard():
    if (os.getenv("RAILWAY_PROJECT_ID"),os.getenv("RAILWAY_ENVIRONMENT_ID"),os.getenv("DATA_DIR")) != (
        "b34e4565-81c2-4626-acd4-8437ef1dc77f","2af7bf16-bac3-463f-a080-1fbd2148ee22","/app/data"):
        raise RuntimeError("Staging only")
    if os.getenv("KURTEX_CORE_STORAGE")!="postgres" or os.getenv("KURTEX_AUX_STORAGE")!="postgres":
        raise RuntimeError("PostgreSQL cutover required")

def download(s3,bucket,key,path,sha):
    body=s3.get_object(Bucket=bucket,Key=key)["Body"]
    try:
        with path.open("wb") as out:
            while chunk:=body.read(256*1024):
                out.write(chunk)
    finally:
        body.close()
    with path.open("rb") as stream:
        if file_digest(stream)[0]!=sha:
            raise RuntimeError("Remote backup digest mismatch")

def restore_legacy(conn,s3,bucket,root):
    results={}
    for schema in ("kurtex_core","kurtex_ai_chats","kurtex_learning","kurtex_knowledge","kurtex_lists","kurtex_ai_budget"):
        key=conn.execute(sql.SQL("SELECT backup_key FROM {} WHERE version=1").format(
            sql.Identifier(schema,"migration_receipt"))).fetchone()[0]
        if key is None:
            results[schema]={"source_backup":False}
            continue
        if not re.fullmatch(r"backups/staging-cleanup/[0-9a-f]{32}/[0-9a-f]{64}\.sqlite3",key):
            raise RuntimeError("Unrecognized backup key")
        path=root/(schema+".sqlite3")
        download(s3,bucket,key,path,key.rsplit("/",1)[-1].split(".")[0])
        # Restore into a new file, not the original application volume.
        from scripts.backup_sqlite import snapshot
        restored=root/(schema+"-restored.sqlite3")
        snapshot(path,restored)
        a,b=report(path),report(restored)
        if a["counts"]!=b["counts"] or a["row_fingerprints"]!=b["row_fingerprints"]:
            raise RuntimeError("Legacy restored database mismatch")
        results[schema]={"source_backup":True,"restored":True,"tables":len(a["counts"])}
    receipt=conn.execute("SELECT snapshot_sha256 FROM kurtex_lists.gateway_migration_receipt WHERE version=1").fetchone()
    if not receipt:
        raise RuntimeError("Missing gateway migration receipt")
    if receipt[0]:
        path=root/"gateway.sqlite3"
        sha=hashlib.sha256()
        with path.open("wb") as out,conn.cursor(name="gateway_restore") as cur:
            cur.execute("SELECT payload FROM kurtex_lists.gateway_backup_chunks ORDER BY ordinal")
            for row in cur:
                out.write(row[0]);sha.update(row[0])
        if sha.hexdigest()!=receipt[0]:
            raise RuntimeError("Gateway snapshot mismatch")
        from scripts.backup_sqlite import snapshot
        restored=root/"gateway-restored.sqlite3"
        snapshot(path,restored)
        a,b=report(path),report(restored)
        if a["counts"]!=b["counts"] or a["row_fingerprints"]!=b["row_fingerprints"]:
            raise RuntimeError("Gateway restore mismatch")
        # Also persist an off-volume copy, independent of PostgreSQL.
        key="backups/phase2-gateway/"+uuid.uuid4().hex+"/"+receipt[0]+".sqlite3"
        with path.open("rb") as f:
            s3.upload_fileobj(f,bucket,key)
        download(s3,bucket,key,root/"gateway-readback.sqlite3",receipt[0])
        results["gateway"]={"restored":True,"backup_key":key}
    else:
        results["gateway"]={"source_backup":False}
    return results

def tables(conn):
    return conn.execute("SELECT table_schema,table_name FROM information_schema.tables WHERE table_schema=ANY(%s) AND table_type='BASE TABLE' ORDER BY table_schema,table_name",(list(SCHEMAS),)).fetchall()

def rows_json(conn,qualified):
    with conn.cursor(name="snapshot_"+uuid.uuid4().hex) as cur:
        cur.execute(sql.SQL("SELECT row_to_json(t)::text FROM {} t").format(qualified))
        for row in cur:
            yield row[0]

def backup_table(conn,s3,bucket,root,schema,table):
    qualified=sql.Identifier(schema,table)
    path=root/"table.jsonl.gz"
    def source_rows():
        with gzip.open(path,"wt",encoding="utf-8",newline="\n") as f:
            for value in rows_json(conn,qualified):
                f.write(value+"\n")
                yield (value,)
    expected=fingerprint(source_rows())
    with path.open("rb") as f:
        sha,size=file_digest(f);f.seek(0)
        key="backups/phase2-cleanup/"+uuid.uuid4().hex+"/"+schema+"."+table+"-"+sha+".jsonl.gz"
        s3.upload_fileobj(f,bucket,key)
    restored=root/"readback.jsonl.gz"
    download(s3,bucket,key,restored,sha)
    temp=sql.Identifier("restore_"+uuid.uuid4().hex)
    conn.execute(sql.SQL("CREATE TEMP TABLE {} ON COMMIT DROP AS SELECT * FROM {} WITH NO DATA").format(temp,qualified))
    with gzip.open(restored,"rt",encoding="utf-8") as f,conn.cursor() as cur:
        cur.executemany(sql.SQL("INSERT INTO {} SELECT * FROM json_populate_record(NULL::{},%s::json)").format(temp,qualified),
                        ((line.rstrip("\n"),) for line in f))
    actual=fingerprint((v,) for v in rows_json(conn,temp))
    if expected!=actual:
        raise RuntimeError("PostgreSQL logical restore mismatch: "+schema+"."+table)
    conn.execute(sql.SQL("DROP TABLE {}").format(temp))
    path.unlink();restored.unlink()
    return {"key":key,"rows":expected[0],"sha256":sha,"bytes":size}

def cleanup(conn):
    ids={str(uid) for uid,extra in conn.execute("SELECT id,extra_json FROM kurtex_core.users") if fixture_user(uid,extra)}
    protected=str(os.environ["STAGING_DEVELOPER_ID"])
    ids.discard(protected)
    cases={cid for cid,payload in conn.execute("SELECT id,data_json FROM kurtex_core.cases") if fixture_case(cid,payload)}
    # The fleet index preserves the original scalar fixture marker.
    knowledge={cid for cid,payload in conn.execute("SELECT case_id,payload FROM kurtex_knowledge.fleet_cases") if fixture_case(cid,payload) and cid not in cases}
    confirmed=cases|knowledge
    result={"cases_pending_review":len(cases),"knowledge_removed":0,"lessons_removed":0,"lists_removed":0,"list_entries_removed":0,"chats_removed":0,"accounts_removed":0,"accounts_retained":0}
    # Core case records require full board/reference reconciliation; do not
    # delete them in this auxiliary cleanup. Their indexed evidence is synthetic.
    if knowledge:
        result["knowledge_removed"]=conn.execute("DELETE FROM kurtex_knowledge.fleet_cases WHERE case_id=ANY(%s)",(list(knowledge),)).rowcount
    if confirmed:
        result["lessons_removed"]+=conn.execute("DELETE FROM kurtex_learning.lessons WHERE source_type='case' AND source_key=ANY(%s)",(["case:"+x for x in confirmed],)).rowcount
    for lid,name,owner in conn.execute("SELECT id,name,created_by FROM kurtex_lists.lists").fetchall():
        if name not in LIST_NAMES or owner not in ids:
            continue
        authors={r[0] for r in conn.execute("SELECT updated_by FROM kurtex_lists.entries WHERE list_id=%s",(lid,))}
        authors.update(r[0] for r in conn.execute("SELECT actor FROM kurtex_lists.entry_audit WHERE list_id=%s",(lid,)))
        if not authors<=ids:
            continue
        if conn.execute("SELECT to_regclass('kurtex_lists.gateway_audit_map')").fetchone()[0]:
            conn.execute("DELETE FROM kurtex_lists.gateway_audit_map WHERE canonical_id IN (SELECT id FROM kurtex_lists.entry_audit WHERE list_id=%s)",(lid,))
        result["list_entries_removed"]+=conn.execute("DELETE FROM kurtex_lists.entries WHERE list_id=%s",(lid,)).rowcount
        conn.execute("DELETE FROM kurtex_lists.entry_audit WHERE list_id=%s",(lid,))
        conn.execute("DELETE FROM kurtex_lists.list_appearance WHERE list_id=%s",(lid,))
        result["lists_removed"]+=conn.execute("DELETE FROM kurtex_lists.lists WHERE id=%s",(lid,)).rowcount
    for uid,payload in conn.execute("SELECT id,chats FROM kurtex_ai_chats.users").fetchall():
        if uid not in ids:continue
        chats=json.loads(payload)
        keep=[]
        for chat in chats:
            if isinstance(chat,dict) and CHAT_TITLE.fullmatch(str(chat.get("title") or "")):
                result["chats_removed"]+=1
                cid=str(chat.get("id") or "")
                if cid:
                    prefix="chat:"+uid+":"+cid+":"
                    result["lessons_removed"]+=conn.execute("DELETE FROM kurtex_learning.lessons WHERE source_type='chat' AND left(source_key,length(%s::text))=%s",(prefix,prefix)).rowcount
            else:keep.append(chat)
        if not keep:
            conn.execute("DELETE FROM kurtex_ai_chats.users WHERE id=%s",(uid,))
        elif keep!=chats:
            conn.execute("UPDATE kurtex_ai_chats.users SET chats=%s WHERE id=%s",(json.dumps(keep,ensure_ascii=False),uid))
    # Remove accounts only if no remaining durable record mentions their ID.
    # Exclude migration receipts/backup archives, not application rows.
    references=set()
    if ids:
        pattern=re.compile(r"(?<![0-9])(?:"+"|".join(map(re.escape,sorted(ids)))+r")(?![0-9])")
        for schema,table in tables(conn):
            if table in {"migration_receipt","gateway_migration_receipt","gateway_backup_chunks","gateway_audit_map","migrations"} or (schema,table) in {("kurtex_core","users"),("kurtex_core","workspace_presence"),("kurtex_runtime","web_codes"),("kurtex_runtime","remember_grants"),("kurtex_ai_budget","ai_budget")}:
                continue
            for row in rows_json(conn,sql.Identifier(schema,table)):
                references.update(m.group() for m in pattern.finditer(row))
        removable=ids-references
        if removable:
            nums=[int(x) for x in removable]
            conn.execute("DELETE FROM kurtex_core.workspace_presence WHERE user_id=ANY(%s)",(nums,))
            conn.execute("DELETE FROM kurtex_runtime.web_codes WHERE uid=ANY(%s)",(nums,))
            conn.execute("DELETE FROM kurtex_runtime.remember_grants WHERE uid=ANY(%s)",(nums,))
            conn.execute("DELETE FROM kurtex_ai_budget.ai_budget WHERE actor=ANY(%s)",(list(removable),))
            result["accounts_removed"]=conn.execute("DELETE FROM kurtex_core.users WHERE id=ANY(%s)",(nums,)).rowcount
        result["accounts_retained"]=len(references)
    return result

def run():
    guard()
    with pool().connection() as conn,conn.transaction(),tempfile.TemporaryDirectory(prefix="phase2-recovery-") as tmp:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex-phase2-cleanup-v1',0))")
        conn.execute("SET LOCAL statement_timeout='120s'")
        for name in ("kurtex-core-writer-v1","kurtex_lists-writer-v1","kurtex_ai_chats-writer-v1","kurtex_learning-writer-v1","kurtex_knowledge-writer-v1","kurtex_ai_budget-writer-v1"):
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(name,))
        conn.execute("CREATE SCHEMA IF NOT EXISTS kurtex_maintenance")
        conn.execute("""CREATE TABLE IF NOT EXISTS kurtex_maintenance.phase2_cleanup_receipt(
            version integer PRIMARY KEY, recovery jsonb NOT NULL, backups jsonb NOT NULL,
            result jsonb NOT NULL, completed_at timestamptz NOT NULL DEFAULT now())""")
        old=conn.execute("SELECT result FROM kurtex_maintenance.phase2_cleanup_receipt WHERE version=1").fetchone()
        if old:return old[0]
        s3,bucket=client();root=Path(tmp)
        legacy=restore_legacy(conn,s3,bucket,root)
        affected={
          "kurtex_core":("users","workspace_presence"),
          "kurtex_lists":("lists","entries","entry_audit","list_appearance","gateway_audit_map"),
          "kurtex_ai_chats":("users",),"kurtex_learning":("lessons",),
          "kurtex_knowledge":("fleet_cases",),"kurtex_runtime":("web_codes","remember_grants"),
          "kurtex_ai_budget":("ai_budget",)}
        backups={}
        for schema,table in tables(conn):
            if table in affected.get(schema,()):
                backups[schema+"."+table]=backup_table(conn,s3,bucket,root,schema,table)
        result=cleanup(conn)
        conn.execute("INSERT INTO kurtex_maintenance.phase2_cleanup_receipt(version,recovery,backups,result) VALUES(1,%s,%s,%s)",(Jsonb(legacy),Jsonb(backups),Jsonb(result)))
        return result
