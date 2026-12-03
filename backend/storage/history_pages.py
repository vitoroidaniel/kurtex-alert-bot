"""Bounded PostgreSQL and SQLite history queries without a global case snapshot."""
import base64
import binascii
import json
from backend.storage import db

DONE_WHERE = """status='done' AND NOT COALESCE(json_extract(data_json,'$.board_hidden'),0)
 AND EXISTS (SELECT 1 FROM json_each(data_json,'$.workspace_history') h
 WHERE CASE WHEN h.type='object' THEN json_extract(h.value,'$.action') END='close')"""

def unit_key(value):
    return str(value or "").strip().lstrip("#").casefold()


def case_unit_key(case):
    return unit_key(case.get("unit_number") or case.get("unit") or case.get("unit_no") or case.get("id"))


def iter_done(data_dir):
    """Yield closed board cases from one read snapshot with bounded buffering."""
    postgres = db.postgres_enabled()
    query = "SELECT data_json FROM cases WHERE " + (PG_DONE_WHERE if postgres else DONE_WHERE) + " ORDER BY opened_at DESC, id DESC"
    with db.read_conn(data_dir) as conn:
        if postgres:
            with conn.stream(query) as rows:
                for row in rows:
                    yield json.loads(row["data_json"])
        else:
            for row in conn.execute(query):
                yield json.loads(row["data_json"])


def encode_cursor(stamp, cid):
    return base64.urlsafe_b64encode(json.dumps([stamp,cid],separators=(",",":")).encode()).decode().rstrip("=")

def decode_cursor(value):
    if not value or len(value)>2048:
        raise ValueError("Invalid history cursor.")
    try:
        row=json.loads(base64.b64decode(value+"="*(-len(value)%4),altchars=b"-_",validate=True))
        if not isinstance(row,list) or len(row)!=2 or not all(isinstance(v,str) for v in row):
            raise ValueError()
        if len(row[0])>128 or not row[1] or len(row[1])>256:
            raise ValueError()
        return tuple(row)
    except (ValueError,UnicodeError,TypeError,binascii.Error):
        raise ValueError("Invalid history cursor.") from None

SORTS = {
    "newest": "opened_at DESC,id DESC",
    "oldest": "opened_at ASC,id ASC",
    "unit": "unit_number COLLATE NOCASE ASC,id ASC",
    "driver": "driver_name COLLATE NOCASE ASC,id ASC",
    "status": "status ASC,id ASC",
}

PG_DONE_WHERE = """status='done'
 AND COALESCE(data_json::jsonb->>'board_hidden','false') NOT IN ('true','1')
 AND EXISTS (SELECT 1 FROM jsonb_array_elements(
 CASE WHEN jsonb_typeof(data_json::jsonb->'workspace_history')='array'
 THEN data_json::jsonb->'workspace_history' ELSE '[]'::jsonb END) h(value)
 WHERE h.value->>'action'='close')"""


def postgres_page(data_dir, *, where, params, limit, offset, boundary, skip_total, match, sort):
    if where == DONE_WHERE:
        where = PG_DONE_WHERE
    clause=where
    args=list(params)
    if boundary:
        clause+=" AND (opened_at,id)<(?,?)"
        args.extend(boundary)
    with db.read_conn(data_dir) as conn:
        if match is None:
            total=None if skip_total else conn.execute("SELECT count(*) FROM cases WHERE "+where,params).fetchone()[0]
            rows=conn.execute("SELECT opened_at,id,data_json FROM cases WHERE "+clause+
                " ORDER BY "+SORTS[sort]+" LIMIT ? OFFSET ?",(*args,limit+1,0 if boundary else offset)).fetchall()
        else:
            # Maintain existing Python filter semantics without loading all rows.
            # Native typed SQL filters can replace this streaming scan incrementally.
            total=None if skip_total else 0
            rows=[]
            skipped=0
            scan_where=clause if skip_total else where
            scan_args=args if skip_total else params
            # For exact totals, continue counting after collecting the page.
            # For count-free cursor reads, SQL already enforces the boundary.
            # Do not compare database text ordering with Python Unicode ordering.
            select="SELECT opened_at,id,data_json FROM cases WHERE "
            if boundary and not skip_total:
                # The database is the authority on cursor ordering. Count and
                # collect separately inside the same repeatable-read snapshot.
                with conn.stream("SELECT data_json FROM cases WHERE "+where,params) as cursor:
                    total=sum(1 for row in cursor if match(row["data_json"]))
                scan_where,scan_args=clause,args
            with conn.stream(select+scan_where+" ORDER BY "+SORTS[sort],scan_args) as cursor:
                for row in cursor:
                    if not match(row["data_json"]):
                        continue
                    if total is not None and not boundary:
                        total+=1
                    if not boundary and skipped<offset:
                        skipped+=1
                        continue
                    if len(rows)<limit+1:
                        rows.append(row)
                    if len(rows)>limit and (skip_total or boundary):
                        break
        more=len(rows)>limit
        rows=rows[:limit]
        return {"records":[json.loads(r["data_json"]) for r in rows],"total":total,"has_more":more,
                "next_cursor":encode_cursor(rows[-1]["opened_at"],rows[-1]["id"]) if more and rows and sort=="newest" else None,
                "sort":sort}


def page(data_dir, *, where, params=(), limit=100, offset=0, cursor="", skip_total=False, match=None, sort="newest"):
    if sort not in SORTS or (cursor and sort != "newest"):
        raise ValueError("Unsupported history sort or cursor.")
    limit=max(1,min(int(limit),500))
    offset=max(0,int(offset))
    boundary=decode_cursor(cursor) if cursor else None
    if db.postgres_enabled():
        return postgres_page(data_dir,where=where,params=params,limit=limit,offset=offset,boundary=boundary,
                             skip_total=skip_total,match=match,sort=sort)
    with db.read_conn(data_dir) as conn:
        if match is not None:
            conn.create_function("v2_case_matches",1,match,deterministic=True)
            where="("+where+") AND v2_case_matches(data_json)=1"
        conn.execute("BEGIN")
        try:
            total=None if skip_total else conn.execute("SELECT count(*) FROM cases WHERE "+where,params).fetchone()[0]
            clause=where
            args=list(params)
            if boundary:
                clause+=" AND (opened_at,id) < (?,?)"
                args.extend(boundary)
            rows=conn.execute("SELECT opened_at,id,data_json FROM cases WHERE "+clause+
                              " ORDER BY "+SORTS[sort]+" LIMIT ? OFFSET ?",
                              (*args,limit+1,0 if boundary else offset)).fetchall()
            more=len(rows)>limit
            rows=rows[:limit]
            result={"records":[json.loads(r["data_json"]) for r in rows],"total":total,"has_more":more,
                    "next_cursor":encode_cursor(rows[-1]["opened_at"],rows[-1]["id"]) if more and rows and sort=="newest" else None, "sort": sort}
            conn.execute("COMMIT")
            return result
        except BaseException:
            conn.execute("ROLLBACK")
            raise
