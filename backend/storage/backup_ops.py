"""Developer-only backup operations. Never execute user-supplied shell or SQL."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
try:
    import fcntl
except ImportError:  # Windows local dev/test host
    fcntl = None
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import uuid

DATA = Path(os.environ.get("KURTEX_BACKUP_DATA_DIR", "/app/data"))
PREFIX = re.compile(r"sqlite/\d{8}T\d{6}Z-(?:pre-start|hourly|manual)-[0-9a-f]{12}/")
NAME = re.compile(r"[a-zA-Z0-9_.-]+\.sqlite3")
FIELDS = {
    "deleted_case": (),
    "expenses": ("amount", "repair_amount", "expenses", "shop_info"),
    "issue": ("issue_text", "description"),
    "equipment": ("unit_number", "vehicle_type"),
    "load": ("load_type", "pickup", "delivery", "setpoint", "current_temp", "temp_recorder"),
}

def now():
    return datetime.now(timezone.utc)

def client():
    import boto3
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=os.environ["KURTEX_BACKUP_ENDPOINT"],
        aws_access_key_id=os.environ["KURTEX_BACKUP_ACCESS_KEY"],
        aws_secret_access_key=os.environ["KURTEX_BACKUP_SECRET_KEY"],
        region_name=os.environ.get("KURTEX_BACKUP_REGION", "auto"),
        config=Config(signature_version="s3v4", s3={"addressing_style": os.environ.get("KURTEX_BACKUP_ADDRESSING", "virtual")},
                      connect_timeout=10, read_timeout=60, retries={"max_attempts": 3})), os.environ["KURTEX_BACKUP_BUCKET"]

def read_manifest(s3, bucket, prefix):
    if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
        raise ValueError("Invalid recovery point.")
    response = s3.get_object(Bucket=bucket, Key=prefix+"manifest.json")
    with closing(response["Body"]) as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Invalid manifest size.")
    doc = json.loads(raw)
    stamp = datetime.strptime(prefix.split("/")[1].split("-")[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    if abs((datetime.fromisoformat(doc["created_at"]) - stamp).total_seconds()) > 2:
        raise ValueError("Invalid manifest timestamp.")
    if doc["reason"] != prefix.split("/")[1].split("-")[1] and not (doc["reason"] == "pre-start" and "-pre-start-" in prefix):
        raise ValueError("Invalid manifest reason.")
    names = set()
    for item in doc["files"]:
        name = item["name"]
        if not NAME.fullmatch(name) or name in names or item["key"] != prefix+name or not re.fullmatch("[0-9a-f]{64}", item["sha256"]) or not isinstance(item["size"], int) or item["size"] <= 0:
            raise ValueError("Invalid manifest file.")
        names.add(name)
    if "kurtex.sqlite3" not in names:
        raise ValueError("Recovery point has no case database.")
    return dict(doc, prefix=prefix)

def list_points(s3=None, bucket=None):
    if s3 is None:
        s3, bucket = client()
    points = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="sqlite/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith("/manifest.json") and PREFIX.fullmatch(key[:-len("manifest.json")]):
                points.append(read_manifest(s3, bucket, key[:-len("manifest.json")]))
    return sorted(points, key=lambda p:p["created_at"], reverse=True)

def retention_keep(points, current):
    """Keep all recent hourly points, newest per UTC day/week, and deployment/manual points for 90d."""
    keep, days, weeks = set(), set(), set()
    for p in sorted(points, key=lambda p:p["created_at"], reverse=True):
        stamp = datetime.fromisoformat(p["created_at"])
        age = current - stamp
        day = stamp.date()
        week = stamp.isocalendar()[:2]
        if not keep or age <= timedelta(hours=48):
            keep.add(p["prefix"])
        if age <= timedelta(days=30) and day not in days:
            keep.add(p["prefix"])
            days.add(day)
        if age <= timedelta(weeks=12) and week not in weeks:
            keep.add(p["prefix"])
            weeks.add(week)
        if p["reason"] in ("pre-start", "manual") and age <= timedelta(days=90):
            keep.add(p["prefix"])
    return keep

def retention():
    s3, bucket = client()
    points = list_points(s3, bucket)
    if not points:
        return 0
    # Never prune if the latest recovery point is stale or cannot be verified.
    if now() - datetime.fromisoformat(points[0]["created_at"]) > timedelta(hours=2):
        return 0
    keep = retention_keep(points, now())
    candidates = [p for p in points if p["prefix"] not in keep]
    if not candidates:
        return 0
    verify_point(points[0]["prefix"], s3, bucket)
    for p in candidates:
        # Remove manifest first so interrupted pruning cannot advertise an incomplete point.
        s3.delete_object(Bucket=bucket, Key=p["prefix"]+"manifest.json")
        for item in p["files"]:
            s3.delete_object(Bucket=bucket, Key=item["key"])
    return len(candidates)

def download(s3, bucket, item, path):
    checksum = hashlib.sha256()
    size = 0
    with closing(s3.get_object(Bucket=bucket, Key=item["key"])["Body"]) as stream, path.open("wb") as output:
        for chunk in iter(lambda:stream.read(1024*1024), b""):
            size += len(chunk)
            if size > item["size"]:
                raise ValueError("Backup size mismatch.")
            checksum.update(chunk)
            output.write(chunk)
    if size != item["size"] or checksum.hexdigest() != item["sha256"]:
        raise ValueError("Backup checksum mismatch.")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Backup integrity check failed.")

def verify_point(prefix, s3=None, bucket=None):
    if s3 is None:
        s3, bucket = client()
    point = read_manifest(s3, bucket, prefix)
    with tempfile.TemporaryDirectory(prefix="kurtex-verify-") as tmp:
        for item in point["files"]:
            download(s3, bucket, item, Path(tmp)/item["name"])
    return {"verified":len(point["files"]), "prefix":prefix}

@contextmanager
def backup_lock():
    if fcntl is None:
        raise RuntimeError("POSIX file locking is required for backup operations.")
    with (DATA/".database-backup.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield

def status():
    path = DATA/"backup_status.json"
    try:
        data = json.loads(path.read_text())
        data["offsite_enabled"] = os.environ.get("KURTEX_OFFSITE_ENABLED") == "1"
        try:
            data["offsite_status"] = json.loads((DATA/"offsite_status.json").read_text())
        except (OSError,ValueError):
            pass
        try:
            data["restore_drill"] = json.loads((DATA/"restore_drill_status.json").read_text())
        except (OSError,ValueError):
            pass
        return data
    except (OSError, ValueError):
        return {}

def set_status(state, reason, detail=""):
    previous = status()
    stamp = now().isoformat()
    entry = {"state":state,"reason":reason,"at":stamp,"detail":detail}
    payload = dict(previous, state=state, reason=reason, updated_at=stamp, detail=detail, events=(previous.get("events", [])+[entry])[-100:])
    if state == "verified":
        payload["last_success"] = payload["updated_at"]
    tmp = DATA/(".backup-status-"+uuid.uuid4().hex)
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, DATA/"backup_status.json")

def notify_failure(reason, error):
    # Keep credentials and raw exceptions out of notifications.
    try:
        with closing(sqlite3.connect(DATA/"kurtex.sqlite3", timeout=10)) as conn:
            for (uid,) in conn.execute("SELECT id FROM users WHERE role='developer'").fetchall():
                nid = "backup-"+uuid.uuid4().hex
                stamp = now().isoformat()
                item = {"id":nid,"user":str(uid),"kind":"developer","type":"backup_failure",
                        "title":"Database backup failed","message":reason+": "+error+"; check Database & Recovery.",
                        "severity":"warning","seen":False,"created_at":stamp}
                conn.execute("INSERT INTO notifications(id,user_key,created_at,seen,data_json) VALUES(?,?,?,?,?)",
                             (nid,str(uid),stamp,0,json.dumps(item)))
            conn.commit()
    except Exception:
        print("[DATABASE BACKUP] dashboard alert unavailable", flush=True)
    # Telegram alert to the configured developer, including startup failures.
    try:
        import urllib.request
        token = os.environ.get("BOT_TOKEN", "")
        uid = os.environ.get("DEVELOPER_ID", "")
        if token and uid.lstrip("-").isdigit():
            request = urllib.request.Request("https://api.telegram.org/bot"+token+"/sendMessage",
                data=json.dumps({"chat_id":int(uid),"text":"Kurtex database backup failed: "+reason+" ("+error+"). Check Railway logs."}).encode(),
                headers={"Content-Type":"application/json"})
            with urllib.request.urlopen(request, timeout=8) as response:
                response.read()
    except Exception:
        print("[DATABASE BACKUP] Telegram alert unavailable", flush=True)

def run_backup(reason, prune=False):
    from backup_start import backup
    with backup_lock():
        set_status("running", reason)
        try:
            prefix = backup(reason)
            set_status("verified", reason, prefix)
        except Exception as exc:
            set_status("failed", reason, type(exc).__name__)
            notify_failure(reason, type(exc).__name__)
            raise
        if prune:
            try:
                daily_restore_drill(prefix)
            except Exception as exc:
                notify_failure("restore drill", type(exc).__name__)
                print("[DATABASE BACKUP] Restore drill failed",type(exc).__name__,flush=True)
            try:
                removed = retention()
                print("[DATABASE BACKUP] Retention removed", removed, "expired recovery points", flush=True)
            except Exception as exc:
                notify_failure("retention", type(exc).__name__)
                print("[DATABASE BACKUP] Retention failed", type(exc).__name__, flush=True)
        return prefix

def financial_sql(ref):
    return "json_object(" + ",".join("'"+key+"',json_extract("+ref+".data_json,'$."+key+"')" for key in FIELDS["expenses"]) + ")"

def install_audit():
    """Persist all canonical financial changes, including direct SQL and case deletion."""
    old, new = financial_sql("OLD"), financial_sql("NEW")
    actor = "CASE WHEN json_extract(NEW.data_json,\'$.workspace_history[#-1].created_at\') = NEW.updated_at THEN coalesce(json_extract(NEW.data_json,\'$.workspace_history[#-1].author_id\'),\'\') ELSE \'\' END"
    with closing(sqlite3.connect(DATA/"kurtex.sqlite3", timeout=30)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS financial_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, event TEXT NOT NULL,
            before_json TEXT, after_json TEXT, created_at TEXT NOT NULL,
            actor_id TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '')""")
        conn.execute("CREATE INDEX IF NOT EXISTS financial_audit_case ON financial_audit(case_id,id)")
        if not conn.execute("SELECT 1 FROM financial_audit LIMIT 1").fetchone():
            conn.execute("INSERT INTO financial_audit(case_id,event,after_json,created_at) SELECT cases.id,\'baseline\',"+financial_sql("cases")+",strftime(\'%Y-%m-%dT%H:%M:%fZ\',\'now\') FROM cases WHERE trim(coalesce(cases.amount,\'\')) != \'\' OR coalesce(json_extract(cases.data_json,\'$.repair_amount\'),\'\') != \'\' OR coalesce(json_array_length(json_extract(cases.data_json,\'$.expenses\')),0)>0")
        for name, event, caseid, before, after, condition in (
            ("insert","INSERT","NEW.id","NULL",new,""),
            ("update","UPDATE OF data_json","NEW.id",old,new," WHEN "+old+" IS NOT "+new),
            ("delete","DELETE","OLD.id",old,"NULL",""),
        ):
            actor_sql = actor if name != "delete" else "\'\'"
            conn.execute("CREATE TRIGGER IF NOT EXISTS financial_audit_"+name+" AFTER "+event+" ON cases"+condition+
                         " BEGIN INSERT INTO financial_audit(case_id,event,before_json,after_json,created_at,actor_id) VALUES("+caseid+",'"+name+"',"+before+","+after+",strftime('%Y-%m-%dT%H:%M:%fZ','now'),"+actor_sql+"); END")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS financial_audit_projected_amount AFTER UPDATE OF amount ON cases
            WHEN OLD.amount IS NOT NEW.amount AND OLD.data_json IS NEW.data_json
            BEGIN INSERT INTO financial_audit(case_id,event,before_json,after_json,created_at)
            VALUES(NEW.id,\'projected_amount\',json_object(\'amount\',OLD.amount),json_object(\'amount\',NEW.amount),strftime(\'%Y-%m-%dT%H:%M:%fZ\',\'now\')); END""")
        install_expense_constraints(conn)
        for verb in ("UPDATE","DELETE"):
            conn.execute("CREATE TRIGGER IF NOT EXISTS financial_audit_no_"+verb.lower()+" BEFORE "+verb+" ON financial_audit BEGIN SELECT RAISE(ABORT, \'Financial audit is append-only\'); END")
        conn.commit()

def live_case(conn, cid):
    row = conn.execute("SELECT data_json FROM cases WHERE id=?", (cid,)).fetchone()
    if not row:
        raise LookupError("Case not found in current database.")
    raw = row[0]
    return json.loads(raw), hashlib.sha256(raw.encode()).hexdigest()

def historical_case(prefix, cid):
    if prefix == "recycle-bin":
        from backend.storage import db, recycle_bin
        with db.read_conn(DATA) as conn:
            return recycle_bin.latest(conn,cid)
    s3, bucket = client()
    point = read_manifest(s3, bucket, prefix)
    item = next(x for x in point["files"] if x["name"] == "kurtex.sqlite3")
    with tempfile.TemporaryDirectory(prefix="kurtex-restore-") as tmp:
        path = Path(tmp)/"kurtex.sqlite3"
        download(s3,bucket,item,path)
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT data_json FROM cases WHERE id=?", (cid,)).fetchone()
            if not row:
                raise LookupError("Case not found in selected backup.")
            return json.loads(row[0]), item["sha256"]

def select_fields(case, group):
    if group not in FIELDS:
        raise ValueError("Unsupported field group.")
    values = {key:case.get(key, [] if key == "expenses" else "") for key in FIELDS[group]}
    for key in values:
        if values[key] is None:
            values[key] = [] if key == "expenses" else ""
    if group == "expenses":
        from backend.ai.fleet_expenses import case_total_cents, normalize_expenses, expenses_total_str
        cents = case_total_cents(case)
        if cents <= 0:
            raise ValueError("Selected recovery point has no positive repair cost. Refusing to erase current expenses.")
        values["amount"] = f"{cents//100}.{cents%100:02d}"
        backup_types = [
            item["type"].strip()
            for item in (values["expenses"] if isinstance(values["expenses"], list) else [])
            if isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"].strip()
        ]
        existing = normalize_expenses(values["expenses"], strict=True, allowed_types=backup_types or None)
        if not existing or not expenses_total_str(existing):
            values["expenses"] = [{"id":"legacy-recovery","type":"Shop repair" if values["shop_info"] else "Other",
                                   "shop":str(values["shop_info"] or "")[:500], "amount":values["amount"]}]
        else:
            if expenses_total_str(existing) != values["amount"]:
                raise ValueError("Backup expense totals conflict. Review this case manually.")
            values["expenses"] = existing
        values["repair_amount"] = ""
    return values

def preview(prefix, cid, group):
    if prefix == "recycle-bin" and group != "deleted_case":
        raise ValueError("Recycle Bin supports entire deleted case recovery only.")
    from backend.storage import db
    saved, checksum = historical_case(prefix, cid)
    with db.read_conn(DATA) as conn:
        if group == "deleted_case":
            if conn.execute("SELECT 1 FROM cases WHERE id=?", (cid,)).fetchone():
                raise ValueError("Case already exists. Use selective field recovery.")
            validate_deleted_case(conn,saved,cid)
            return {"current":{"status":"deleted"}, "backup":deleted_summary(saved), "revision":"deleted", "checksum":checksum}
        current, revision = live_case(conn, cid)
    return {"current":{k:current.get(k) for k in FIELDS[group]}, "backup":select_fields(saved,group),
            "revision":revision,"checksum":checksum}

def apply_restore(prefix, cid, group, revision, checksum, actor):
    from backend.storage import db, case_store
    saved, actual_checksum = historical_case(prefix, cid)
    if actual_checksum != checksum:
        raise ValueError("Backup changed. Preview again.")
    if group == "deleted_case":
        if revision != "deleted":
            raise ValueError("Invalid deleted case preview.")
        run_backup("manual")
        with db.write_tx(DATA) as conn:
            validate_deleted_case(conn,saved,cid)
            if prefix == "recycle-bin":
                from backend.storage import recycle_bin
                _, latest_checksum = recycle_bin.latest(conn,cid)
                if latest_checksum != checksum:
                    raise ValueError("Archived case changed. Preview again.")
            restored = dict(saved)
            restored.pop("_board_move_undo",None)
            restored["updated_at"] = now().isoformat()
            restored.setdefault("workspace_history",[]).append({"action":"restore_deleted","author":str(actor.get("name","Developer")), "author_id":str(actor["id"]), "created_at":restored["updated_at"],"source":prefix})
            case_store._upsert_case_row(conn,restored,event_type="restore_deleted",actor_id=str(actor["id"]),actor_name=str(actor.get("name","Developer")))
            conn.execute("INSERT INTO financial_audit(case_id,event,after_json,created_at,actor_id,source) VALUES(?,?,?,?,?,?)",(cid,"restore_deleted",json.dumps({k:restored.get(k) for k in FIELDS["expenses"]}),restored["updated_at"],str(actor["id"]),prefix))
        return {"changed":True,"warning":"Case and stored references restored. Missing external attachment bytes cannot be recreated."}
    values = select_fields(saved,group)
    # Verify the rollback point before any case write. Recheck revision inside the transaction.
    run_backup("manual")
    with db.write_tx(DATA) as conn:
        case, actual_revision = live_case(conn,cid)
        if actual_revision != revision:
            raise ValueError("Case changed since preview. Preview again.")
        before = {k:case.get(k) for k in FIELDS[group]}
        if before == values:
            return {"changed":False}
        changes = [{"field":k,"from":str(before.get(k)),"to":str(v)} for k,v in values.items() if before.get(k)!=v]
        case.update(values)
        report = case.get("report_data")
        if isinstance(report, dict):
            for key,value in values.items():
                report_key = "load" if key == "load_type" else key
                if report_key in report and key != "expenses":
                    report[report_key] = value
        case["updated_at"] = now().isoformat()
        case.setdefault("workspace_history",[]).append({"action":"restore","author":str(actor.get("name","Developer")),
            "author_id":str(actor["id"]),"created_at":case["updated_at"],"changes":changes,"source":prefix})
        case_store._upsert_case_row(conn,case,event_type="restore",actor_id=str(actor["id"]),actor_name=str(actor.get("name","Developer")))
        conn.execute("INSERT INTO financial_audit(case_id,event,before_json,after_json,created_at,actor_id,source) VALUES(?,?,?,?,?,?,?)",
                     (cid,"restore:"+group,json.dumps(before),json.dumps(values),case["updated_at"],str(actor["id"]),prefix))
    return {"changed":True}

def audit(cid=None):
    from backend.storage import db
    with db.read_conn(DATA) as conn:
        sql = "SELECT * FROM financial_audit"
        rows = conn.execute(sql+(" WHERE case_id=?" if cid else "")+" ORDER BY id DESC LIMIT 100", (cid,) if cid else ()).fetchall()
        return [dict(row) for row in rows]

def stats(integrity=False):
    with closing(sqlite3.connect((DATA/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as conn:
        if integrity:
            return {"integrity":conn.execute("PRAGMA integrity_check").fetchall()}
        return {"cases":conn.execute("SELECT count(*) FROM cases").fetchone()[0],
                "stored_amounts":conn.execute("SELECT count(*) FROM cases WHERE trim(coalesce(amount,''))!=''").fetchone()[0],
                "page_count":conn.execute("PRAGMA page_count").fetchone()[0],
                "audit_records":conn.execute("SELECT count(*) FROM financial_audit").fetchone()[0]}

def case_history(cid):
    from backend.storage import db
    with db.read_conn(DATA) as conn:
        case, _ = live_case(conn, cid)
        return {"history": (case.get("workspace_history") or [])[-100:], "financial": audit(cid)}


def expense_diagnostics(cid=""):
    """Read-only audit; report data and prior edits are candidates, never live values."""
    from collections import Counter
    from backend.ai.fleet_expenses import resolve_case_expense
    counts = Counter()
    examples = []
    with closing(sqlite3.connect((DATA/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        query = "SELECT id, amount, data_json FROM cases"
        rows = conn.execute(query + (" WHERE id=?" if cid else ""), (cid,) if cid else ())
        for case_id, projected, raw in rows:
            case = json.loads(raw)
            resolved = resolve_case_expense(case)
            counts["scanned"] += 1
            counts[resolved["status"]] += 1
            if str(case.get("shop_info") or "").strip() and resolved["status"] == "missing":
                counts["shop_without_amount"] += 1
            report = case.get("report_data")
            report = report if isinstance(report, dict) else {}
            candidates = {}
            if str(projected or "").strip() and str(projected).strip() != str(case.get("amount") or "").strip():
                candidates["projected_amount"] = projected
            for key in ("amount", "repair_amount"):
                if report.get(key) is not None and str(report[key]).strip() and str(report[key]).strip() != resolved["legacy_raw"]:
                    candidates["report_data."+key] = report[key]
            history = []
            for event in case.get("workspace_history") or []:
                if not isinstance(event, dict):
                    continue
                for change in event.get("changes") or []:
                    if isinstance(change, dict) and change.get("field") in ("amount", "repair_amount", "expenses"):
                        history.append({"date": event.get("created_at"), "field": change["field"],
                                        "from": change.get("from"), "to": change.get("to")})
            if candidates:
                counts["alternate_field_candidates"] += 1
            if history and resolved["status"] == "missing":
                counts["missing_with_history"] += 1
            if cid or (len(examples) < 25 and (candidates or resolved["conflicts"] or
                       (resolved["status"] == "missing" and history))):
                examples.append({"case_id": case_id, "resolution": resolved,
                                 "amount": case.get("amount"), "repair_amount": case.get("repair_amount"),
                                 "expenses": case.get("expenses"), "alternate_fields": candidates,
                                 "history": history[-10:]})
    if cid and not counts["scanned"]:
        raise LookupError("Case not found in current database.")
    return {"read_only": True, "counts": dict(counts), "examples": examples,
            "note": "Alternate fields and history require verification; no values were restored."}

def deleted_summary(case):
    return {"id":case.get("id"),"status":case.get("status"),"unit_number":case.get("unit_number"),
            "issue":case.get("issue_text") or case.get("description"),
            "amount":case.get("amount"),"expenses":case.get("expenses"),"notes":len(case.get("workspace_notes") or []),
            "attachment_references":len(case.get("workspace_attachments") or []),
            "warning":"External attachments are references only; missing files cannot be recovered from SQLite."}

def validate_deleted_case(conn, case, cid):
    if not isinstance(case,dict) or str(case.get("id")) != cid:
        raise ValueError("Backup case identity mismatch.")
    if conn.execute("SELECT 1 FROM cases WHERE id=?", (cid,)).fetchone():
        raise ValueError("Case already exists. Recovery will not overwrite it.")
    if not conn.execute("SELECT 1 FROM case_events WHERE case_id=? AND event_type='deleted'",(cid,)).fetchone():
        raise ValueError("No deletion marker found. Review this case manually.")
    for key,table in (("workspace_notes","case_notes"),("workspace_attachments","case_attachments")):
        for item in case.get(key) or []:
            if isinstance(item,dict) and item.get("id") and conn.execute("SELECT 1 FROM "+table+" WHERE id=?",(str(item["id"]),)).fetchone():
                raise ValueError("A historical child record already exists. Review manually.")
    if case.get("workspace_request_id") and conn.execute("SELECT 1 FROM cases WHERE workspace_request_id=?",(case["workspace_request_id"],)).fetchone():
        raise ValueError("Case request identity is already in use.")

def install_expense_constraints(conn):
    """Enforce structured item validity only on new or changed breakdowns; preserve legacy raw amounts."""
    path = "$.expenses"
    value = "json_extract(NEW.data_json,'"+path+"')"
    kind = "json_type(NEW.data_json,'"+path+"')"
    # Numeric strings produced by normalize_expenses; no currency guesses, negatives, NaN or ranges.
    # Allow manager-configured expense type labels (non-empty text up to 64 chars).
    invalid = """CASE WHEN json_type(NEW.data_json,'$.expenses') NOT IN ('array','null') THEN 1
        WHEN json_array_length(NEW.data_json,'$.expenses') > 50 THEN 1
        WHEN EXISTS (SELECT 1 FROM json_each(NEW.data_json,'$.expenses') AS item
          WHERE CASE WHEN item.type <> 'object' THEN 1 ELSE
            CASE WHEN typeof(json_extract(item.value,'$.type')) <> 'text'
              OR length(trim(json_extract(item.value,'$.type'))) < 1
              OR length(trim(json_extract(item.value,'$.type'))) > 64
            OR coalesce(length(json_extract(item.value,'$.shop')),0)>500
            OR (coalesce(json_extract(item.value,'$.amount'),'') <> '' AND (
              typeof(json_extract(item.value,'$.amount')) NOT IN ('text','integer','real')
              OR trim(CAST(json_extract(item.value,'$.amount') AS TEXT)) GLOB '*[^0-9.]*'
              OR trim(CAST(json_extract(item.value,'$.amount') AS TEXT)) NOT GLOB '*[0-9]*'
              OR length(CAST(json_extract(item.value,'$.amount') AS TEXT))-length(replace(CAST(json_extract(item.value,'$.amount') AS TEXT),'.',''))>1
              OR (instr(CAST(json_extract(item.value,'$.amount') AS TEXT),'.')>0 AND length(substr(CAST(json_extract(item.value,'$.amount') AS TEXT),instr(CAST(json_extract(item.value,'$.amount') AS TEXT),'.')+1))>2)
              OR CAST(json_extract(item.value,'$.amount') AS REAL)>10000000
            )) THEN 1 ELSE 0 END END) THEN 1
        WHEN (SELECT coalesce(sum(CAST(json_extract(item.value,'$.amount') AS REAL)),0)
            FROM json_each(NEW.data_json,'$.expenses') AS item WHERE item.type='object') > 10000000 THEN 1 ELSE 0 END"""
    for name,event,condition in (("insert","INSERT",""),("update","UPDATE OF data_json"," AND ("+value+" IS NOT json_extract(OLD.data_json,'"+path+"'))")):
        trig = "expense_shape_"+name
        existing = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (trig,)).fetchone()
        if existing and existing[0] and "'Road service'" in existing[0]:
            conn.execute("DROP TRIGGER IF EXISTS "+trig)
        conn.execute("CREATE TRIGGER IF NOT EXISTS "+trig+" BEFORE "+event+
                     " ON cases WHEN "+kind+" IS NOT NULL"+condition+" AND ("+invalid+
                     ")=1 BEGIN SELECT RAISE(ABORT,'Invalid structured repair expense'); END")

def daily_restore_drill(prefix):
    """Download and verify a recovery point once per UTC day. Never write the production DB."""
    p=DATA/"restore_drill_status.json"
    today=now().date().isoformat()
    try:
        if json.loads(p.read_text()).get("day")==today:
            return
    except (OSError,ValueError):
        pass
    s3,bucket=client()
    point=read_manifest(s3,bucket,prefix)
    with tempfile.TemporaryDirectory(prefix="kurtex-restore-drill-") as tmp:
        for item in point["files"]:
            download(s3,bucket,item,Path(tmp)/item["name"])
        with closing(sqlite3.connect((Path(tmp)/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as conn:
            from backend.storage.migration_guard import capture
            result=capture(conn)
        status={"day":today,"prefix":prefix,"databases":len(point["files"]),"cases":len(result["cases"]),"cents":result["cents"]}
    temp=DATA/(".restore-drill-"+uuid.uuid4().hex)
    temp.write_text(json.dumps(status))
    os.replace(temp,p)
    print("[DATABASE BACKUP] RESTORE DRILL VERIFIED",status,flush=True)
