"""Independent fleet sheets in the existing Kurtex SQLite database."""
import json
import math
import uuid
from datetime import date
from backend.storage.db import read_conn, write_tx

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS fleet_sheets (id TEXT PRIMARY KEY, name TEXT NOT NULL, columns_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_rows (id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL REFERENCES fleet_sheets(id), position INTEGER NOT NULL, values_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1)",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_rows ON fleet_sheet_rows(sheet_id, position, id)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_audit (id INTEGER PRIMARY KEY, sheet_id TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
)
class Conflict(Exception): pass
class Missing(Exception): pass

def init():
    with write_tx() as db:
        for sql in SCHEMA:
            db.execute(sql)

def columns():
    return [{"id": uuid.uuid4().hex, "name": n, "type": t} for n,t in [
        ("Trailer No","text"),("Driver","text"),("ETA","date"),("Arrived","checkbox"),("Done","checkbox")]]

def clean_name(value):
    if not isinstance(value,str) or not value.strip() or len(value.strip()) > 100:
        raise ValueError("Name must contain 1–100 characters")
    return value.strip()

def sheet(db, sid):
    s = db.execute("SELECT * FROM fleet_sheets WHERE id=? AND archived=0",(sid,)).fetchone()
    if not s: raise Missing()
    return s

def meta(s):
    return {"id":s["id"],"name":s["name"],"columns":json.loads(s["columns_json"]),"revision":s["revision"],"created_by":s["created_by"]}

def audit(db,sid,actor,action):
    db.execute("INSERT INTO fleet_sheet_audit(sheet_id,actor,action) VALUES(?,?,?)",(sid,actor,action))

def list_sheets():
    init()
    with read_conn() as db:
        return [meta(s) for s in db.execute("SELECT * FROM fleet_sheets WHERE archived=0 ORDER BY name,id")]

def create(name,actor):
    init()
    sid=uuid.uuid4().hex
    with write_tx() as db:
        db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by) VALUES(?,?,?,?)",(sid,clean_name(name),json.dumps(columns()),actor))
        audit(db,sid,actor,"create")
    return sid

def detail(sid,offset,limit):
    init()
    with read_conn() as db:
        s=sheet(db,sid)
        rows=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=? ORDER BY position,id LIMIT ? OFFSET ?",(sid,limit,offset)).fetchall()
        total=db.execute("SELECT COUNT(*) FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]
        return {"sheet":meta(s),"rows":[{"id":r["id"],"revision":r["revision"],"values":json.loads(r["values_json"])} for r in rows],"total":total}

def mutate(sid,body,actor,manager):
    init()
    op=body.get("op")
    with write_tx() as db:
        s=sheet(db,sid)
        if op in ("rename","column","archive"):
            if not manager: raise PermissionError("Manager access required")
            if body.get("revision")!=s["revision"]: raise Conflict()
            if op=="rename":
                db.execute("UPDATE fleet_sheets SET name=?,revision=revision+1 WHERE id=?",(clean_name(body.get("name")),sid))
            elif op=="archive":
                db.execute("UPDATE fleet_sheets SET archived=1,revision=revision+1 WHERE id=?",(sid,))
            else:
                cols=json.loads(s["columns_json"])
                kind=body.get("type")
                if kind not in ("text","number","date","checkbox") or len(cols)>=100: raise ValueError("Invalid column type or column limit reached")
                cols.append({"id":uuid.uuid4().hex,"name":clean_name(body.get("name")),"type":kind})
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
        elif op=="row":
            pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]
            if pos>100000: raise ValueError("Row limit reached")
            db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(?,?,?,?)",(uuid.uuid4().hex,sid,pos,"{}"))
        elif op in ("cell","delete_row"):
            r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,body.get("row"))).fetchone()
            if not r: raise Missing()
            if body.get("revision")!=r["revision"]: raise Conflict()
            if op=="delete_row":
                if not manager: raise PermissionError("Manager access required")
                db.execute("DELETE FROM fleet_sheet_rows WHERE id=?",(r["id"],))
            else:
                col=next((c for c in json.loads(s["columns_json"]) if c["id"]==body.get("column")),None)
                if not col: raise ValueError("Unknown column")
                v=body.get("value")
                t=col["type"]
                if v is not None:
                    if t=="checkbox" and not isinstance(v,bool): raise ValueError("Expected checkbox")
                    if t=="number" and (type(v) not in (int,float) or not math.isfinite(v)): raise ValueError("Expected finite number")
                    if t in ("text","date") and (not isinstance(v,str) or len(v)>10000): raise ValueError("Invalid text")
                    if t=="date": date.fromisoformat(v)
                values=json.loads(r["values_json"])
                values[col["id"]]=v
                db.execute("UPDATE fleet_sheet_rows SET values_json=?,revision=revision+1 WHERE id=?",(json.dumps(values,allow_nan=False),r["id"]))
        else: raise ValueError("Unknown operation")
        audit(db,sid,actor,op)
        return {"ok":True,"revision":r["revision"]+1} if op=="cell" else {"ok":True}
