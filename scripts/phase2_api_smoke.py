"""Read-only authenticated staging API smoke, no browser or public auth bypass.

Uses Flask's local test client and the configured staging developer identity.
Does not send Telegram messages, call external AI, create cases or upload files.
"""
import os
import time
from psycopg.types.json import Jsonb
from backend.storage.postgres_runtime import pool
from backend.storage.user_store import get_user

ROUTES=(
    "/api/frontend/bootstrap","/api/bot/health","/api/cases?filter=all&lite=1&limit=5",
    "/api/cases?filter=workspace_closed&lite=1&include_test=1&limit=5",
    "/api/workspace/board","/api/workspace/agents","/api/workspace/order",
    "/api/workspace/lanes","/api/workspace/version","/api/workspace/presence",
    "/api/workspace/preferences","/api/workspace/quick-replies",
    "/api/agents","/api/shifts","/api/notifications","/api/stats",
    "/api/smart-lists","/api/smart-lists/history?limit=5","/api/ai/chats",
    "/api/ai/knowledge","/api/ai/status","/api/parts/catalog","/api/dashboard/releases",
)

def run():
    from scripts.phase2_recovery_cleanup import guard
    guard()
    from api.server import app
    from backend.database.repositories.ai_budget import _admit
    from backend.storage.postgres_core import Connection
    # Check real PostgreSQL quota operations, with a guaranteed rollback.
    with pool().connection() as conn,conn.transaction():
        conn.execute("SET LOCAL search_path TO kurtex_ai_budget,pg_catalog")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex_ai_budget-writer-v1',0))")
        conn.execute("SAVEPOINT budget_smoke")
        try:
            now=int(time.time())
            adapter=Connection(conn)
            category="phase2-smoke-"+os.urandom(8).hex()
            if not _admit(adapter,"fixture",category,1,1,60,now) or _admit(adapter,"fixture",category,1,1,60,now):
                raise RuntimeError("PostgreSQL quota behavior mismatch")
        finally:
            conn.execute("ROLLBACK TO SAVEPOINT budget_smoke")
            conn.execute("RELEASE SAVEPOINT budget_smoke")
    uid=int(os.environ["STAGING_DEVELOPER_ID"])
    user=get_user(uid)
    if not user or user.get("role")!="developer":
        raise RuntimeError("Configured staging developer unavailable")
    client=app.test_client()
    with client.session_transaction(base_url="https://localhost") as session:
        session["user"]={"id":uid,"first_name":user["name"],"username":user.get("username") or "","role":"developer"}
        session["workspace_csrf"]=os.urandom(32).hex()
    results={}
    for route in ROUTES:
        start=time.monotonic()
        try:
            response=client.get(route,base_url="https://localhost")
            code=response.status_code
            data=response.get_json(silent=True)
            ok=200<=code<300 and isinstance(data,(dict,list))
            if isinstance(data,dict) and data.get("error"):
                ok=False
            if route=="/api/bot/health":
                ok=ok and data.get("storage")=="postgresql"
            results[route]={"status":code,"ok":bool(ok),"ms":round((time.monotonic()-start)*1000)}
        except Exception as exc:
            results[route]={"ok":False,"error_type":type(exc).__name__}
    with pool().connection() as conn,conn.transaction():
        conn.execute("CREATE SCHEMA IF NOT EXISTS kurtex_maintenance")
        conn.execute("""CREATE TABLE IF NOT EXISTS kurtex_maintenance.phase2_api_smoke(
            version integer PRIMARY KEY, passed bigint NOT NULL, failed bigint NOT NULL,
            results jsonb NOT NULL, checked_at timestamptz NOT NULL DEFAULT now())""")
        passed=sum(x["ok"] for x in results.values())
        conn.execute("""INSERT INTO kurtex_maintenance.phase2_api_smoke(version,passed,failed,results)
             VALUES(1,%s,%s,%s) ON CONFLICT(version) DO UPDATE SET passed=excluded.passed,
             failed=excluded.failed,results=excluded.results,checked_at=now()""",
            (passed,len(results)-passed,Jsonb(results)))
    return {"passed":passed,"failed":len(results)-passed,"routes":results}
