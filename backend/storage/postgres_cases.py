"""PostgreSQL case repository, isolated Phase 2 migration candidate.

Not wired into live bot/API. Callers must enforce existing domain permissions.
Never use this candidate as authoritative until migration/recovery gates pass.
"""
from contextlib import contextmanager
import copy
import hashlib
import json
import re

from backend.core.app_time import parse_timestamp
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

SCHEMA_RE = re.compile(r"kurtex_candidate_[a-z0-9_]{1,35}\Z")
DDL = (
    """CREATE TABLE schema_migrations (
        version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE cases (
        id text PRIMARY KEY, revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
        status text NOT NULL, agent_id text, board_stage text NOT NULL,
        unit_number text NOT NULL, opened_at_raw text NOT NULL,
        creator_id text, request_id text, payload jsonb NOT NULL,
        CHECK (jsonb_typeof(payload) = 'object'),
        CHECK (payload ? 'id' AND payload->>'id' = id))""",
    """CREATE UNIQUE INDEX cases_request_unique ON cases(creator_id,request_id)
       WHERE creator_id IS NOT NULL AND request_id IS NOT NULL""",
    """CREATE INDEX cases_history_cursor ON cases(opened_at_raw DESC,id DESC)""",
    """CREATE INDEX cases_status_cursor ON cases(status,opened_at_raw DESC,id DESC)""",
    """CREATE INDEX cases_lane_cursor ON cases(status,board_stage,opened_at_raw DESC,id DESC)""",
    """CREATE INDEX cases_agent_cursor ON cases(agent_id,opened_at_raw DESC,id DESC)""",
    """CREATE INDEX cases_unit_cursor ON cases(unit_number,opened_at_raw DESC,id DESC)""",
    """CREATE TABLE case_children (
        case_id text NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
        collection text NOT NULL CHECK (collection IN
            ('workspace_notes','workspace_attachments','media','workspace_history')),
        ordinal integer NOT NULL CHECK (ordinal >= 0), payload jsonb NOT NULL,
        PRIMARY KEY(case_id,collection,ordinal))""",
    """CREATE TABLE case_mutations (
        actor_id text NOT NULL, operation_id text NOT NULL, fingerprint text NOT NULL,
        case_id text NOT NULL REFERENCES cases(id), resulting_revision bigint NOT NULL,
        PRIMARY KEY(actor_id,operation_id))""",
    """CREATE TABLE case_outbox (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        case_id text NOT NULL REFERENCES cases(id), revision bigint NOT NULL,
        event_type text NOT NULL, actor_id text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(), delivered_at timestamptz,
        UNIQUE(case_id,revision))""",
    """CREATE INDEX case_outbox_pending ON case_outbox(id) WHERE delivered_at IS NULL""",
)
COLLECTIONS = ("workspace_notes", "workspace_attachments", "media", "workspace_history")


class Conflict(RuntimeError):
    """Caller must refresh state or use a new operation ID."""


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def fields(case):
    if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"]:
        raise ValueError("Case must have a nonempty string ID")
    canonical(case)
    def optional(key):
        value = case.get(key)
        return str(value) if value is not None and str(value) != "" else None
    return (case["id"], str(case.get("status") or "open"), optional("agent_id"),
            str(case.get("board_stage") or ""), str(case.get("unit_number") or ""),
            str(case.get("opened_at") or ""), optional("created_by_id"),
            optional("workspace_request_id"), Jsonb(case, dumps=canonical))


def child_rows(case):
    for key in COLLECTIONS:
        items = case.get(key)
        if items is None:
            continue
        if not isinstance(items, list):
            raise ValueError("Invalid case collection")
        for index, item in enumerate(items):
            yield (case["id"], key, index, Jsonb(item, dumps=canonical))


class CaseRepository:
    def __init__(self, dsn, schema, *, max_connections=5):
        if not SCHEMA_RE.fullmatch(schema):
            raise ValueError("Explicit isolated candidate schema required")
        if not dsn or not 1 <= max_connections <= 20:
            raise ValueError("Invalid PostgreSQL configuration")
        self.schema = schema
        self.pool = ConnectionPool(dsn, min_size=1, max_size=max_connections,
                                   timeout=5, max_waiting=20, open=False,
                                   kwargs={"connect_timeout": 5,
                                           "application_name": "kurtex-phase2-candidate"})

    def __enter__(self):
        self.pool.open(wait=True, timeout=10)
        return self

    def __exit__(self, *args):
        self.pool.close()

    @contextmanager
    def transaction(self):
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(
                    sql.Identifier(self.schema)))
                conn.execute("SET LOCAL statement_timeout = '30s'")
                conn.execute("SET LOCAL lock_timeout = '5s'")
                yield conn

    def initialize(self, conn):
        # No IF NOT EXISTS: an existing schema is never overwritten.
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        for statement in DDL:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_migrations(version) VALUES (1)")

    @staticmethod
    def insert(conn, case):
        conn.execute("""INSERT INTO cases
            (id,status,agent_id,board_stage,unit_number,opened_at_raw,
             creator_id,request_id,payload) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                     fields(case))
        CaseRepository.replace_children(conn, case)

    @staticmethod
    def replace_children(conn, case):
        conn.execute("DELETE FROM case_children WHERE case_id=%s", (case["id"],))
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO case_children(case_id,collection,ordinal,payload)
                                VALUES (%s,%s,%s,%s)""", child_rows(case))

    def get(self, case_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT revision,payload FROM cases WHERE id=%s",
                               (case_id,)).fetchone()
            return None if row is None else {"revision": row[0], "case": row[1]}

    def page(self, *, limit=50, before=None, status=None):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Page limit must be between 1 and 100")
        where, args = [], []
        if status is not None:
            where.append("status=%s")
            args.append(status)
        if before is not None:
            if not isinstance(before, (tuple, list)) or len(before) != 2 or not all(isinstance(v, str) for v in before):
                raise ValueError("Invalid cursor")
            where.append("(opened_at_raw,id)<(%s,%s)")
            args.extend(before)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self.transaction() as conn:
            rows = conn.execute("""SELECT id,revision,status,agent_id,board_stage,
                unit_number,opened_at_raw FROM cases""" + clause +
                " ORDER BY opened_at_raw DESC,id DESC LIMIT %s",
                (*args, limit + 1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        keys = ("id", "revision", "status", "agent_id", "board_stage", "unit_number", "opened_at")
        return {"items": [dict(zip(keys, row)) for row in rows],
                "next_cursor": [rows[-1][6], rows[-1][0]] if more else None}

    def claim(self, case_id, *, agent_id, agent_name, agent_username,
              expected_revision, actor_id, operation_id, assigned_at):
        """Candidate atomic claim only; existing business rules still need parity tests."""
        if not all(isinstance(x, str) and x for x in (actor_id, operation_id, case_id, assigned_at)):
            raise ValueError("Missing mutation identity")
        if type(expected_revision) is not int or expected_revision < 1 or type(agent_id) is not int:
            raise ValueError("Invalid revision or agent")
        fingerprint = hashlib.sha256(canonical([case_id, agent_id, agent_name,
            agent_username, expected_revision, assigned_at]).encode()).hexdigest()
        with self.transaction() as conn:
            # Serialize retries of this operation even across different case IDs.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                         (canonical([actor_id, operation_id]),))
            receipt = conn.execute("""SELECT fingerprint,case_id,resulting_revision
                FROM case_mutations WHERE actor_id=%s AND operation_id=%s""",
                (actor_id, operation_id)).fetchone()
            if receipt:
                if receipt[0] != fingerprint:
                    raise Conflict("Operation ID already used with different inputs")
                return {"id": receipt[1], "revision": receipt[2], "replayed": True}
            row = conn.execute("SELECT revision,payload FROM cases WHERE id=%s FOR UPDATE",
                               (case_id,)).fetchone()
            if row is None or row[0] != expected_revision:
                raise Conflict("Case missing or revision changed")
            case = copy.deepcopy(row[1])
            if case.get("status") in ("done", "missed", "closed") or case.get("closed_at") or case.get("agent_id") is not None:
                raise Conflict("Case is no longer available")
            assigned = parse_timestamp(assigned_at)
            opened = parse_timestamp(case.get("opened_at"))
            if assigned is None:
                raise ValueError("Invalid assignment timestamp")
            response_secs = int((assigned - opened).total_seconds()) if opened else None
            case.update(agent_id=agent_id, agent_name=agent_name, agent_username=agent_username,
                        assigned_at=assigned_at, status="assigned", reassigned=False,
                        response_secs=response_secs)
            revision = expected_revision + 1
            conn.execute("""UPDATE cases SET revision=%s,status=%s,agent_id=%s,payload=%s
                            WHERE id=%s""",
                         (revision, "assigned", str(agent_id), Jsonb(case, dumps=canonical), case_id))
            conn.execute("""INSERT INTO case_mutations
                (actor_id,operation_id,fingerprint,case_id,resulting_revision)
                VALUES (%s,%s,%s,%s,%s)""", (actor_id, operation_id, fingerprint, case_id, revision))
            conn.execute("""INSERT INTO case_outbox(case_id,revision,event_type,actor_id)
                VALUES (%s,%s,'assigned',%s)""", (case_id, revision, actor_id))
            return {"id": case_id, "revision": revision, "replayed": False}
