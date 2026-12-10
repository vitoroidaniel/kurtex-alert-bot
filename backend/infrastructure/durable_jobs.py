"""PostgreSQL-backed durable jobs with leases and fencing. No Redis dependency.

At-least-once delivery: handlers must use durable idempotency keys for side effects.
Only the validation runner creates this schema until the production cutover.
"""
import re
import uuid
from psycopg import sql
from psycopg.types.json import Jsonb

class JobQueue:
    def __init__(self, pg, schema, *, runtime=False):
        if not (re.fullmatch(r"kurtex_jobs_[a-f0-9]{32}",schema) or (runtime and schema=="kurtex_runtime_jobs_v1")):
            raise ValueError("Only isolated rehearsal or explicitly provisioned runtime job schemas are supported")
        self.runtime=runtime
        self.schema_name=schema
        self.pg=pg
        self.table=sql.Identifier(schema,"jobs")
        self.schema=sql.Identifier(schema)

    def initialize(self):
        """Create the dedicated queue once; never overwrite an existing schema."""
        with self.pg.transaction() as c:
            if self.runtime:
                c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema_name+":initialize",))
                exists=c.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s",(self.schema_name,)).fetchone()
                if exists:
                    self._verify_runtime(c)
                    return
            c.execute(sql.SQL("CREATE SCHEMA {}").format(self.schema))
            c.execute(sql.SQL("""CREATE TABLE {} (
              id text PRIMARY KEY, kind text NOT NULL, payload jsonb NOT NULL,
              state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','running','done','dead')),
              attempts integer NOT NULL DEFAULT 0, max_attempts integer NOT NULL CHECK(max_attempts BETWEEN 1 AND 20),
              available_at timestamptz NOT NULL DEFAULT now(), lease_until timestamptz, token uuid,
              last_error text, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
            )""").format(self.table))
            c.execute(sql.SQL("CREATE INDEX ON {} (state,available_at,lease_until)").format(self.table))
            if self.runtime:
                c.execute(sql.SQL("CREATE TABLE {} (version integer PRIMARY KEY CHECK(version=1))").format(sql.Identifier(self.schema_name,"schema_version")))
                c.execute(sql.SQL("INSERT INTO {} VALUES(1)").format(sql.Identifier(self.schema_name,"schema_version")))
                self._verify_runtime(c)

    def _verify_runtime(self,conn):
        marker=conn.execute(sql.SQL("SELECT version FROM {}").format(sql.Identifier(self.schema_name,"schema_version"))).fetchall()
        if [r["version"] for r in marker]!=[1]:
            raise RuntimeError("Unknown runtime queue schema version")
        fields={r["column_name"]:r["data_type"] for r in conn.execute(
            "SELECT column_name,data_type FROM information_schema.columns WHERE table_schema=%s AND table_name='jobs'",
            (self.schema_name,))}
        expected={"id":"text","kind":"text","payload":"jsonb","state":"text","attempts":"integer","max_attempts":"integer",
                  "available_at":"timestamp with time zone","lease_until":"timestamp with time zone","token":"uuid",
                  "last_error":"text","created_at":"timestamp with time zone","updated_at":"timestamp with time zone"}
        if fields!=expected:
            raise RuntimeError("Unexpected runtime queue table layout")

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

    def claim(self, lease_seconds=60, *, kinds=None):
        if type(lease_seconds)!=int or not 1<=lease_seconds<=900:
            raise ValueError("Invalid lease")
        if kinds is not None and (not isinstance(kinds,(list,tuple)) or not kinds or
                any(not isinstance(k,str) or not re.fullmatch(r"[a-zA-Z0-9:_-]{1,64}",k) for k in kinds)):
            raise ValueError("Invalid worker job kinds")
        token=uuid.uuid4()
        kind_filter=sql.SQL(" AND kind=ANY(%s::text[])") if kinds is not None else sql.SQL("")
        kind_args=[list(kinds)] if kinds is not None else []
        with self.pg.transaction() as c:
            c.execute(sql.SQL("""UPDATE {} SET state='dead',token=NULL,lease_until=NULL,
                last_error='attempts exhausted',updated_at=now()
                WHERE state='running' AND lease_until<=now() AND attempts>=max_attempts{}""").format(self.table,kind_filter),kind_args)
            return c.execute(sql.SQL("""WITH next_job AS (
                SELECT id FROM {} WHERE attempts<max_attempts AND
                ((state='pending' AND available_at<=now()) OR (state='running' AND lease_until<=now())){}
                ORDER BY available_at,created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
              ) UPDATE {} AS j SET state='running',attempts=j.attempts+1,
                token=%s,lease_until=now()+%s*interval '1 second',updated_at=now()
              FROM next_job WHERE j.id=next_job.id RETURNING j.*""").format(self.table,kind_filter,self.table),(*kind_args,token,lease_seconds)).fetchone()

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

    def stats(self):
        """Aggregate health only; never expose payloads or owner identifiers."""
        with self.pg.transaction(read_only=True) as conn:
            rows=conn.execute(sql.SQL("SELECT state,count(*) AS n FROM {} GROUP BY state").format(self.table)).fetchall()
            counts={state:0 for state in ("pending","running","done","dead")}
            counts.update({r["state"]:r["n"] for r in rows})
            expired=conn.execute(sql.SQL("SELECT count(*) AS n FROM {} WHERE state='running' AND lease_until<=now()").format(self.table)).fetchone()["n"]
            return dict(counts,expired_leases=expired)

    def renew(self, job_id, token, lease_seconds=60):
        if type(lease_seconds)!=int or not 1<=lease_seconds<=900:raise ValueError("Invalid lease")
        with self.pg.transaction() as c:
            return c.execute(sql.SQL("""UPDATE {} SET lease_until=now()+%s*interval '1 second',updated_at=now()
                WHERE id=%s AND token=%s AND state='running' AND lease_until>now()""").format(self.table),(lease_seconds,job_id,token)).rowcount==1
