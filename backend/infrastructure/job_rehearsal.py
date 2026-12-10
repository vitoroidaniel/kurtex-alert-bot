"""Exercise the durable job contract against real PostgreSQL, without external effects."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from psycopg import sql
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.validation_probe import settings
from backend.infrastructure.durable_jobs import JobQueue

def run():
    url,_,private=settings()
    schema="kurtex_jobs_"+uuid.uuid4().hex
    with Postgres(url,private_only=private) as pg:
        q=JobQueue(pg,schema)
        q.initialize()
        try:
            with pg.transaction() as c:
                assert q.enqueue(c,"one","preview",{"case":"synthetic"})
                assert not q.enqueue(c,"one","preview",{"case":"synthetic"})
            try:
                with pg.transaction() as c:
                    q.enqueue(c,"rolled-back","preview",{})
                    raise RuntimeError("rollback")
            except RuntimeError:pass
            with ThreadPoolExecutor(max_workers=4) as pool:
                jobs=[x for x in pool.map(lambda _:q.claim(),range(12)) if x]
            assert len(jobs)==1 and jobs[0]["id"]=="one"
            old=jobs[0]
            assert q.renew(old["id"],old["token"])
            # Simulate a worker crash and expired lease without waiting.
            with pg.transaction() as c:
                c.execute(sql.SQL("UPDATE {} SET lease_until=now()-interval '1 second' WHERE id=%s").format(q.table),("one",))
            new=q.claim()
            assert new["id"]=="one" and new["attempts"]==2 and new["token"]!=old["token"]
            assert not q.complete("one",old["token"])
            assert q.complete("one",new["token"])
            assert not q.complete("one",new["token"])
            with pg.transaction() as c:
                assert q.enqueue(c,"dead","preview",{},max_attempts=1)
            dead=q.claim()
            assert q.fail(dead["id"],dead["token"],"synthetic_failure")
            assert q.claim() is None
            with pg.transaction() as c:
                assert q.enqueue(c,"retry","preview",{},max_attempts=2)
            retry=q.claim()
            assert q.fail(retry["id"],retry["token"],"synthetic_retry")
            assert q.claim() is None
            with pg.transaction() as c:
                c.execute(sql.SQL("UPDATE {} SET available_at=now() WHERE id='retry'").format(q.table))
            retry=q.claim()
            assert retry["attempts"]==2
            assert q.complete(retry["id"],retry["token"])
            with pg.transaction(read_only=True) as c:
                result=c.execute(sql.SQL("SELECT id,state FROM {} ORDER BY id").format(q.table)).fetchall()
                assert result==[{"id":"dead","state":"dead"},{"id":"one","state":"done"},{"id":"retry","state":"done"}]
            return {"claims_tested":12,"single_winner":True,"crash_recovery":True,"stale_token_rejected":True,"retry_and_dead_letter":True,"transactional_enqueue":True}
        finally:
            with pg.transaction() as c:
                c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

if __name__=="__main__":
    import json
    print("[DURABLE JOBS] "+json.dumps(run(),sort_keys=True),flush=True)
