"""PostgreSQL Fleet Sheets repository with explicit transaction boundaries.

This repository is available only for isolated imported schemas. Prepare its
versioned constraints/defaults separately before enabling writes.
"""
import hashlib
import json
import re
import time
from contextlib import contextmanager
from psycopg import sql
from psycopg.rows import dict_row

from backend.core.fleet_sheet_rules import Conflict, Missing
from backend.infrastructure.postgres_fleet_sheet_catalog import FleetSheetCatalog
from backend.infrastructure.postgres_fleet_sheet_grid import FleetSheetGrid
from backend.infrastructure.postgres_fleet_sheet_content import FleetSheetContent


class IndexedRow(dict):
    """Named fields plus ordinal access for the existing grid business rules."""
    def __getitem__(self,key):
        if isinstance(key,int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


def indexed_row(cursor):
    make=dict_row(cursor)
    return lambda values:IndexedRow(make(values))


class PostgresFleetSheets(FleetSheetCatalog,FleetSheetGrid,FleetSheetContent):
    Missing=Missing
    Conflict=Conflict

    def __init__(self,pg,schema,*,presence=None):
        if not re.fullmatch(r"kurtex_sheets_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated sheets rehearsal schemas are supported")
        self.pg=pg
        self.schema=schema
        self.presence=presence

    @contextmanager
    def _connection(self,read_only):
        with self.pg.transaction(read_only=read_only) as conn:
            if read_only:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
            if not read_only:
                # Serialize grid writes, including import tokens, row ordering and
                # access changes. No process-local lock or SQLite fallback.
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":fleet-sheets",))
            previous=conn.row_factory
            conn.row_factory=indexed_row
            try:
                yield conn
            finally:
                conn.row_factory=previous

    def workspace_access_granted(self, user_id):
        with self.read_conn() as conn:
            return conn.execute("SELECT 1 FROM fleet_sheet_workspace_access WHERE user_id=%s",
                                (str(user_id),)).fetchone() is not None

    def set_workspace_access(self, user_id, allowed, actor_id):
        uid, actor = str(user_id), str(actor_id)
        with self.write_tx() as conn:
            if allowed:
                conn.execute("""INSERT INTO fleet_sheet_workspace_access(user_id,granted_by,granted_at)
                             VALUES(%s,%s,to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS'))
                             ON CONFLICT(user_id) DO UPDATE SET granted_by=excluded.granted_by,
                             granted_at=excluded.granted_at""", (uid, actor))
            else:
                conn.execute("DELETE FROM fleet_sheet_workspace_access WHERE user_id=%s", (uid,))
            conn.execute("INSERT INTO fleet_sheet_workspace_access_audit(user_id,actor_id,action) VALUES(%s,%s,%s)",
                         (uid, actor, "grant" if allowed else "revoke"))

    def read_conn(self):
        return self._connection(True)

    def write_tx(self):
        return self._connection(False)

    @staticmethod
    def _many(conn,statement,params):
        with conn.cursor() as cur:
            cur.executemany(statement,params)

    @staticmethod
    def _column_summary(db,sid,cid):
        return db.execute("""
            WITH vals AS (
                SELECT NULLIF(values_json::jsonb -> %s::text,'null'::jsonb) AS v
                FROM fleet_sheet_rows WHERE sheet_id=%s
            ), numbers AS (
                SELECT v, CASE jsonb_typeof(v)
                    WHEN 'number' THEN (v::text)::double precision
                    WHEN 'boolean' THEN CASE WHEN v='true'::jsonb THEN 1.0 ELSE 0.0 END
                    ELSE NULL END AS n FROM vals
            )
            SELECT count(v) AS count, sum(n) AS sum, avg(n) AS avg,
                   count(*) FILTER (WHERE v='true'::jsonb) AS checked FROM numbers
        """,(cid,sid)).fetchone()

    def summary(self,sid):
        with self.read_conn() as db:
            sh=self.sheet(db,sid)
            result=[]
            for col in json.loads(sh["columns_json"]):
                if col["type"] not in ("number","checkbox","duration"):
                    continue
                stats=self._column_summary(db,sid,col["id"])
                result.append({"name":col["name"],"type":col["type"],"count":stats["count"],
                               "sum":stats["sum"] or 0,"avg":stats["avg"]})
            return result

    def summary_fields(self,sid):
        with self.read_conn() as db:
            sh=self.sheet(db,sid)
            row=db.execute("SELECT fields_json FROM fleet_sheet_summary_fields WHERE sheet_id=%s",(sid,)).fetchone()
            fields=json.loads(row["fields_json"]) if row else []
            for item in fields:
                mode=item["mode"]
                if mode=="text":
                    item["result"]=item["value"]
                    continue
                stats=self._column_summary(db,sid,item["column"])
                value=stats[mode]
                item["result"]=0 if mode=="sum" and value is None else value
            return {"revision":sh["revision"],"fields":fields}

    def heartbeat(self,sid,actor,name):
        with self.read_conn() as db:
            self.sheet(db,sid)
        if self.presence is None:
            return []
        from redis.exceptions import RedisError
        # Each sheet uses a bounded sorted set; actor identity is stable across
        # instances. Expired entries are removed atomically.
        key=self.presence.key("sheet-presence:"+hashlib.sha256(sid.encode()).hexdigest())
        uid=str(actor)
        label=str(name or actor)[:100]
        now=time.time()
        script="""
        local old=redis.call('ZRANGE',KEYS[1],0,-1)
        for _,v in ipairs(old) do
            if cjson.decode(v).actor==ARGV[1] then redis.call('ZREM',KEYS[1],v) end
        end
        redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',ARGV[2])
        redis.call('ZADD',KEYS[1],ARGV[3],ARGV[4])
        local total=redis.call('ZCARD',KEYS[1])
        if total>500 then redis.call('ZREMRANGEBYRANK',KEYS[1],0,total-501) end
        redis.call('EXPIRE',KEYS[1],65)
        return redis.call('ZREVRANGE',KEYS[1],0,99)
        """
        try:
            rows=self.presence.client.eval(script,1,key,uid,now-45,now,json.dumps({"actor":uid,"name":label}))
        except RedisError:
            return []
        return sorted((json.loads(r) for r in rows),key=lambda r:(r["name"].casefold(),r["actor"]))
