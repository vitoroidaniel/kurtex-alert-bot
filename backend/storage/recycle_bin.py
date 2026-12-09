"""Recoverable case removal. No automatic irreversible purge."""
import hashlib
import json
from datetime import datetime, timezone
from backend.storage import db

def ensure(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS case_recycle_bin (
        id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL,
        snapshot_json TEXT NOT NULL, sha256 TEXT NOT NULL,
        deleted_at TEXT NOT NULL, actor_id TEXT NOT NULL, actor_name TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS recycle_case_id ON case_recycle_bin(case_id,id DESC)")

def archive(conn, case_id, raw, actor_id, actor_name):
    ensure(conn)
    record=json.loads(raw)
    if not isinstance(record,dict) or str(record.get("id"))!=case_id:
        raise ValueError("Cannot archive an invalid case.")
    checksum=hashlib.sha256(raw.encode("utf-8")).hexdigest()
    conn.execute("INSERT INTO case_recycle_bin(case_id,snapshot_json,sha256,deleted_at,actor_id,actor_name) VALUES(?,?,?,?,?,?)",
                 (case_id,raw,checksum,datetime.now(timezone.utc).isoformat(),str(actor_id),str(actor_name)))

def latest(conn, case_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_recycle_bin'").fetchone():
        raise LookupError("No archived case available.")
    row=conn.execute("SELECT snapshot_json,sha256 FROM case_recycle_bin WHERE case_id=? ORDER BY id DESC LIMIT 1",(case_id,)).fetchone()
    if not row:
        raise LookupError("No archived case available.")
    raw,expected=row
    if hashlib.sha256(raw.encode("utf-8")).hexdigest()!=expected:
        raise ValueError("Archived case checksum mismatch.")
    case=json.loads(raw)
    if str(case.get("id"))!=case_id:
        raise ValueError("Archived case identity mismatch.")
    return case,expected

def list_deleted(data_dir, limit=100):
    with db.read_conn(data_dir) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_recycle_bin'").fetchone():
            return []
        rows=conn.execute("""SELECT r.case_id,r.deleted_at,r.actor_name,r.snapshot_json
            FROM case_recycle_bin r WHERE r.id=(SELECT max(a.id) FROM case_recycle_bin a WHERE a.case_id=r.case_id)
            AND NOT EXISTS (SELECT 1 FROM cases c WHERE c.id=r.case_id)
            ORDER BY r.id DESC LIMIT ?""",(min(100,max(1,int(limit))),)).fetchall()
        result=[]
        for row in rows:
            case=json.loads(row["snapshot_json"])
            result.append({"case_id":row["case_id"],"deleted_at":row["deleted_at"],"actor_name":row["actor_name"],
                           "unit_number":str(case.get("unit_number") or ""), "amount":str(case.get("amount") or ""),
                           "status":str(case.get("status") or "")})
        return result
