"""Security event history; do not store tokens, payloads or exception messages."""
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from backend.storage import db

logger=logging.getLogger(__name__)
ACTIONS={"backup now","backup verify","restore apply","restore preview","access denied","csrf rejected","authenticator enrollment","authenticator verification","session revoke","login throttled","login rejected","telegram assertion replay"}

def record(data_dir, actor_id, action, outcome, case_id=""):
    if action not in ACTIONS or outcome not in ("success","failure","denied"):
        return
    try:
        with db.write_tx(data_dir) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS security_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, actor_id TEXT NOT NULL,
                action TEXT NOT NULL, outcome TEXT NOT NULL, case_id TEXT NOT NULL
            )""")
            conn.execute("INSERT INTO security_events(created_at,actor_id,action,outcome,case_id) VALUES(?,?,?,?,?)",
                         (datetime.now(timezone.utc).isoformat(),str(actor_id)[:32],action,outcome,str(case_id)[:128]))
    except Exception:
        logger.exception("Security audit event could not be persisted")

def recent(data_dir):
    with db.read_conn(data_dir) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='security_events'").fetchone():
            return []
        return [dict(row) for row in conn.execute("SELECT * FROM security_events ORDER BY id DESC LIMIT 100")]

def storage_health(data_dir):
    path=Path(data_dir)
    usage=shutil.disk_usage(path)
    files=[]
    for file in sorted(path.glob("*.sqlite3")):
        if file.is_file():
            files.append({"name":file.name,"bytes":file.stat().st_size})
    return {"capacity_bytes":usage.total,"free_bytes":usage.free,"used_percent":round(100*usage.used/usage.total,1),
            "warning":usage.free<max(512*1024*1024,usage.total*0.1),"databases":files}
