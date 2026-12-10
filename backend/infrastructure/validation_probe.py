"""Synthetic mainline PostgreSQL/Redis rehearsal. Never imports live data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import sqlite3
import uuid
from urllib.parse import urlsplit

from backend.infrastructure.postgres import Postgres
from backend.infrastructure.cache import Cache
from backend.ai.fleet_expenses import case_total_cents

VALIDATION_PROJECT="408ec8e6-fdac-4c62-87d5-0721aa938711"

def settings():
    mode=os.environ.get("KURTEX_VALIDATION_MODE")
    pg=os.environ["VALIDATION_DATABASE_URL"]
    redis=os.environ["VALIDATION_REDIS_URL"]
    if mode=="railway":
        if os.environ.get("RAILWAY_PROJECT_ID")!=VALIDATION_PROJECT or os.environ.get("RAILWAY_ENVIRONMENT_NAME")!="validation":
            raise RuntimeError("Rehearsal is permitted only in the isolated validation project")
        return pg,redis,True
    if mode=="ci" and os.environ.get("GITHUB_ACTIONS")=="true":
        if any(urlsplit(u).hostname not in ("127.0.0.1","localhost") for u in (pg,redis)):
            raise RuntimeError("CI requires local test services")
        return pg,redis,False
    raise RuntimeError("No authorized validation environment")

def synthetic_rows():
    fixtures=[{"id":"legacy","amount":"$1,200.50"},
              {"id":"breakdown","amount":"500","expenses":[{"type":"Parts","amount":"300.25"},{"type":"Labor","amount":"199.75"}]},
              {"id":"missing","amount":""},
              {"id":"alias","repair_amount":"125.75"}]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE cases(id TEXT PRIMARY KEY, data_json TEXT NOT NULL)")
        db.executemany("INSERT INTO cases VALUES(?,?)",[(c["id"],json.dumps(c,sort_keys=True)) for c in fixtures])
        return [(cid,json.loads(raw)) for cid,raw in db.execute("SELECT id,data_json FROM cases ORDER BY id")]

def require(condition,message):
    if not condition:raise RuntimeError(message)

def run():
    from psycopg import sql
    from psycopg.types.json import Jsonb
    pg_url,redis_url,private=settings()
    name="kurtex_probe_"+uuid.uuid4().hex
    schema=sql.Identifier(name)
    def table(n):return sql.Identifier(name,n)
    cases=table("cases")
    audit=table("financial_audit")
    outbox=table("outbox")
    cache=Cache(redis_url,name,private_only=private)
    rows=synthetic_rows()
    expected={cid:case_total_cents(c) for cid,c in rows}
    require(sum(expected.values())==182625,"Unexpected legacy financial fixture")
    try:
        with Postgres(pg_url,private_only=private) as pg:
            with pg.transaction() as conn:
                conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
                conn.execute(sql.SQL("CREATE TABLE {} (id text PRIMARY KEY, raw jsonb NOT NULL, amount_cents bigint NOT NULL CHECK(amount_cents>=0), revision bigint NOT NULL DEFAULT 0)").format(cases))
                conn.execute(sql.SQL("CREATE TABLE {} (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, case_id text NOT NULL REFERENCES {}(id), before_cents bigint NOT NULL, after_cents bigint NOT NULL)").format(audit,cases))
                conn.execute(sql.SQL("CREATE TABLE {} (id text PRIMARY KEY, case_id text NOT NULL REFERENCES {}(id), state text NOT NULL CHECK(state IN ('pending','done')))").format(outbox,cases))
                for cid,c in rows:
                    conn.execute(sql.SQL("INSERT INTO {}(id,raw,amount_cents) VALUES(%s,%s,%s)").format(cases),(cid,Jsonb(c),expected[cid]))
            try:
                with pg.transaction(read_only=True) as conn:
                    stored=conn.execute(sql.SQL("SELECT id,raw,amount_cents FROM {} ORDER BY id").format(cases)).fetchall()
                    require({r["id"]:r["amount_cents"] for r in stored}==expected,"Financial mismatch")
                    require({r["id"]:r["raw"] for r in stored}==dict(rows),"Record mismatch")
                # Simultaneous writers must not overwrite a newer revision.
                def mutate(_):
                    with pg.transaction() as conn:
                        changed=conn.execute(sql.SQL("UPDATE {} SET amount_cents=amount_cents+100,revision=revision+1 WHERE id='legacy' AND revision=0 RETURNING amount_cents").format(cases)).fetchone()
                        if not changed:return False
                        conn.execute(sql.SQL("INSERT INTO {}(case_id,before_cents,after_cents) VALUES('legacy',%s,%s)").format(audit),(expected["legacy"],changed["amount_cents"]))
                        conn.execute(sql.SQL("INSERT INTO {} VALUES('case-legacy-v1','legacy','pending')").format(outbox))
                        return True
                with ThreadPoolExecutor(max_workers=4) as pool:
                    winners=sum(pool.map(mutate,range(12)))
                require(winners==1,"Concurrent revision check failed")
                try:
                    with pg.transaction() as conn:
                        conn.execute(sql.SQL("UPDATE {} SET amount_cents=0 WHERE id='legacy'").format(cases))
                        raise ValueError("synthetic rollback")
                except ValueError:pass
                # Claim durable jobs transactionally; Redis is not the durable queue.
                def claim(_):
                    with pg.transaction() as conn:
                        row=conn.execute(sql.SQL("SELECT id FROM {} WHERE state='pending' FOR UPDATE SKIP LOCKED LIMIT 1").format(outbox)).fetchone()
                        if not row:return False
                        conn.execute(sql.SQL("UPDATE {} SET state='done' WHERE id=%s").format(outbox),(row["id"],))
                        return True
                with ThreadPoolExecutor(max_workers=4) as pool:
                    claimed=sum(pool.map(claim,range(8)))
                require(claimed==1,"Durable job claim mismatch")
                with pg.transaction(read_only=True) as conn:
                    total=conn.execute(sql.SQL("SELECT sum(amount_cents) AS total FROM {}").format(cases)).fetchone()["total"]
                    records=conn.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(audit)).fetchone()["n"]
                    require(total==sum(expected.values())+100 and records==1,"Rollback or audit mismatch")
                require(cache.set("presence","synthetic",ttl=30) and cache.get("presence")=="synthetic","Redis cache roundtrip failed")
                # A simulated unavailable Redis does not change the durable total.
                from redis.exceptions import ConnectionError
                from unittest.mock import patch
                with patch.object(cache.client,"get",side_effect=ConnectionError("synthetic")):
                    require(cache.get("presence") is None,"Cache fallback failed")
                with pg.transaction(read_only=True) as conn:
                    require(conn.execute(sql.SQL("SELECT sum(amount_cents) AS total FROM {}").format(cases)).fetchone()["total"]==total,"Cache affected durable data")
                return {"status":"passed","synthetic_cases":len(rows),"financial_import_cents":sum(expected.values()),
                        "concurrent_writers":12,"successful_writes":winners,"durable_jobs_claimed":claimed,
                        "rollback_verified":True,"redis_roundtrip":True,"cache_fallback":True}
            finally:
                with pg.transaction() as conn:
                    conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
    finally:cache.close()

def main():
    # Fail closed, without exposing driver errors containing connection details.
    try:result=run()
    except Exception as exc:
        print("[MAINLINE VALIDATION] FAILED",type(exc).__name__,flush=True)
        raise SystemExit(1) from None
    print("[MAINLINE VALIDATION] "+json.dumps(result,sort_keys=True),flush=True)
    if os.environ.get("KURTEX_VALIDATION_MODE")=="railway":
        from http.server import BaseHTTPRequestHandler,HTTPServer
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path!="/health/ready":
                    self.send_error(404);return
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"validation passed"}')
            def log_message(self,*args):pass
        HTTPServer(("0.0.0.0",int(os.getenv("PORT","8080"))),Handler).serve_forever()

if __name__=="__main__":main()
