"""PostgreSQL-backed durable jobs with leases and fencing. No Redis dependency.

At-least-once delivery: handlers must use durable idempotency keys for side effects.
Only the validation runner creates this schema until the production cutover.
"""
import re
import uuid
from psycopg import sql
from psycopg.types.json import Jsonb

class JobQueue:
    def __init__(self, pg, schema):
        if not re.fullmatch(r"kurtex_jobs_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated rehearsal schemas are supported")
        self.pg=pg
        self.table=sql.Identifier(schema,"jobs")
        self.schema=sql.Identifier(schema)

    def initialize(self):
        with self.pg.transaction() as c:
            c.execute(sql.SQL("CREATE SCHEMA {}").format(self.schema))
            c.execute(sql.SQL("""CREATE TABLE {} (
              id text PRIMARY KEY, kind text NOT NULL, payload jsonb NOT NULL,
              state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','running','done','dead')),
              attempts integer NOT NULL DEFAULT 0, max_attempts integer NOT NULL CHECK(max_attempts BETWEEN 1 AND 20),
              available_at timestamptz NOT NULL DEFAULT now(), lease_until timestamptz, token uuid,
              last_error text, created_at timestamptz NOT NULL DEFAULT now(),
              updated_at timestamptz NOT NULL DEFAULT now()
            )""").format(self.table))
            c.execute(sql.SQL("CREATE INDEX ON {} (state,available_at,lease_until)").format(self.table))

    def enqueue(self, conn, key, kind, payload, max_attempts=5):
        """Use the caller's transaction so business writes and job creation can commit together."""
        if not isinstance(key,str) or not 1<=len(key)<=160 or not re.fullmatch(r"[a-zA-Z0-9:_-]+",key):
            raise ValueError("Invalid idempotency key")
        if not isinstance(kind,str) or not re.fullmatch(r"[a-zA-Z0-9:_-]{1,64}",kind):
            raise ValueError("Invalid job kind")
        if not isinstance(payload,dict) or type(max_attempts)!=int or not 1<=max_attempts<=20:
            raise ValueError("Invalid job payload or attempts")
        from json import dumps
        if len(dumps(payload,allow_nan=False).encode())>65536:
            raise ValueError("Job payload too large")
        row=conn.execute(sql.SQL("INSERT INTO {} (id,kind,payload,max_attempts) VALUES(%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING RETURNING id").format(self.table),(key,kind,Jsonb(payload),max_attempts)).fetchone()
        if row:return True
        existing=conn.execute(sql.SQL("SELECT kind,payload,max_attempts FROM {} WHERE id=%s").format(self.table),(key,)).fetchone()
        if not existing or existing["kind"]!=kind or existing["payload"]!=payload or existing["max_attempts"]!=max_attempts:
            raise ValueError("Idempotency key reused for different work")
        return False

    def claim(self, lease_seconds=60):
        if type(lease_seconds)!=int or not 1<=lease_seconds<=900:
            raise ValueError("Invalid lease")
        token=uuid.uuid4()
        with self.pg.transaction() as c:
            c.execute(sql.SQL("""UPDATE {} SET state='dead',token=NULL,lease_until=NULL,
                last_error='attempts exhausted',updated_at=now()
                WHERE state='running' AND lease_until<=now() AND attempts>=max_attempts""").format(self.table))
            return c.execute(sql.SQL("""WITH next_job AS (
                SELECT id FROM {} WHERE attempts<max_attempts AND
                ((state='pending' AND available_at<=now()) OR (state='running' AND lease_until<=now()))
                ORDER BY available_at,created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
              ) UPDATE {} AS j SET state='running',attempts=j.attempts+1,
                token=%s,lease_until=now()+%s*interval '1 second',updated_at=now()
              FROM next_job WHERE j.id=next_job.id RETURNING j.*""").format(self.table,self.table),(token,lease_seconds)).fetchone()

    def complete(self, job_id, token):
        with self.pg.transaction() as c:
            return c.execute(sql.SQL("""UPDATE {} SET state='done',token=NULL,lease_until=NULL,updated_at=now()
                WHERE id=%s AND token=%s AND state='running' AND lease_until>now()""").format(self.table),(job_id,token)).rowcount==1

    def fail(self, job_id, token, error_code):
        if not isinstance(error_code,str) or not re.fullmatch(r"[a-zA-Z0-9_:-]{1,80}",error_code):
            raise ValueError("Use a sanitized error code")
        with self.pg.transaction() as c:
            return c.execute(sql.SQL("""UPDATE {} SET state=CASE WHEN attempts>=max_attempts THEN 'dead' ELSE 'pending' END,
                token=NULL,lease_until=NULL,last_error=%s,updated_at=now(),
                available_at=now()+LEAST(300,power(2,attempts)::integer)*interval '1 second'
                WHERE id=%s AND token=%s AND state='running' AND lease_until>now()""").format(self.table),(error_code,job_id,token)).rowcount==1

    def renew(self, job_id, token, lease_seconds=60):
        if type(lease_seconds)!=int or not 1<=lease_seconds<=900:raise ValueError("Invalid lease")
        with self.pg.transaction() as c:
            return c.execute(sql.SQL("""UPDATE {} SET lease_until=now()+%s*interval '1 second',updated_at=now()
                WHERE id=%s AND token=%s AND state='running' AND lease_until>now()""").format(self.table),(lease_seconds,job_id,token)).rowcount==1
