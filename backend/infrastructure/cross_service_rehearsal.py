"""Shared-schema integration test: real bot handler, API SSO and durable knowledge worker.
External Telegram delivery is mocked. Browser gateways are not launched here.
No production credentials or databases are accepted by the parent rehearsal.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import time
from urllib.parse import parse_qs,urlsplit
from unittest.mock import patch
from backend.infrastructure.fleet_knowledge_worker import FleetKnowledgeWorker
from backend.infrastructure.telegram_postgres_rehearsal import exercise
from backend.infrastructure.redis_presence import RedisPresence
from backend.web_sso import CLIENTS,_challenge
from backend.infrastructure.validation_probe import settings

def verify(pg,services,app,root,redis_url,private):
    settings()
    from psycopg import sql
    with pg.transaction() as conn:
        conn.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} (chat_id bigint, message_id bigint, expires bigint, PRIMARY KEY (chat_id,message_id))").format(sql.Identifier('kurtex_aux_'+services.import_id,'web_account_codes_web_code_messages')))
    cid="cross-service-report"
    services.lifecycle.create_case(cid,"Fixture Driver","driver","Fleet Operations","Brake repair")
    assert services.lifecycle.assign_case(cid,101,"Fixture Agent","fixture_agent")
    origins={key:"https://"+key+".example.test" for key in CLIENTS}
    env={CLIENTS[k]:v for k,v in origins.items()}
    env.update(KURTEX_RUNTIME="telegram-postgres",BOT_TOKEN="123456:FIXTURE",REPORTS_GROUP_ID="-100",DATA_DIR=str(root/"unused-path"))
    with patch.dict("os.environ",env):
        clients={}
        for kind,origin in origins.items():
            browser=app.test_client()
            verifier=secrets.token_urlsafe(48);state=secrets.token_urlsafe(24)
            assert browser.get("/auth/web/start",query_string={"client":kind,"state":state,"challenge":_challenge(verifier)}).status_code==302
            csrf=browser.get("/login").get_json()["csrf"]
            result=browser.post("/auth/account-code",data={"code":services.tokens.issue_code(101),"csrf":csrf})
            assert result.status_code==302 and result.headers["Location"].startswith(origin+"/auth/complete?")
            payload={"client":kind,"state":state,"verifier":verifier,"code":parse_qs(urlsplit(result.headers["Location"]).query)["code"][0]}
            client=app.test_client()
            exchanged=client.post("/api/web/exchange",json=payload)
            if kind=="admin":
                assert exchanged.status_code==403, "Only developers may access the admin portal"
                continue
            assert exchanged.status_code==200,(kind,exchanged.status_code)
            client.set_cookie("session",exchanged.get_json()["session_cookie"])
            assert client.post("/api/web/exchange",json=payload).status_code==401
            assert client.get("/api/frontend/bootstrap").get_json()["user"]["id"]==101
            clients[kind]=client
        # The real Telegram conversation resumes and commits the report to the
        # same PostgreSQL import used by each authenticated frontend identity.
        asyncio.run(exercise(pg,services.import_id,root,case_id=cid,standalone=False))
        def observe(pair):
            kind,client=pair
            started=time.perf_counter()
            response=client.get("/api/workspace/board")
            assert response.status_code==200,(kind,response.status_code)
            payload=response.get_json()
            assert any(c.get("full_id")==cid for c in payload["cases"]),kind
            return round((time.perf_counter()-started)*1000,2)
        with ThreadPoolExecutor(max_workers=3) as pool:
            latency=list(pool.map(observe,clients.items()))
        worker=FleetKnowledgeWorker(pg,services.import_id)
        for _ in range(20):
            if not worker.run_once(200):break
        else:raise AssertionError("Knowledge backlog did not drain")
        with worker.index.connect() as conn:
            row=conn.execute("SELECT payload FROM fleet_cases WHERE case_id=%s",(cid,)).fetchone()
            assert row and json.loads(row["payload"])["issue_text"]=="Fixture repair"
        assert worker.run_once()==0
        presence=RedisPresence(redis_url,"cross-"+services.import_id,private_only=private)
        try:
            for kind in clients:
                assert presence.heartbeat(kind,{"user_id":"101","workspace":"board","user_name":"Fixture Agent"})
            assert len(presence.rows("board"))==3
            for kind in clients:presence.remove(kind,101)
            assert not presence.rows("board")
        finally:presence.cache.close()
        print("[CROSS SERVICE REHEARSAL] "+json.dumps({"client_sso":list(clients),"telegram_report_visible":True,
            "durable_knowledge_worker":True,"redis_presence":True,"board_read_ms":latency,
            "scope":"synthetic shared database; frontend identities, not browser gateways; offline Telegram"},sort_keys=True),flush=True)
