"""Fail-closed migration rehearsal and transactional financial invariants."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

FINANCIAL = ("amount", "repair_amount", "expenses", "shop_info")
CHILDREN = ("case_notes", "case_attachments")
LEGACY = ("cases.json","users.json","active_alerts.json","dashboard_preferences.json",
          "frontend_preferences.json","role_permissions.json","dashboard_notifications.json",
          "notifications.json","workspace_card_order.json")

class MigrationSafetyError(RuntimeError):
    pass

def table_exists(conn, table):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())

def capture(conn):
    from backend.ai.fleet_expenses import case_total_cents
    result = {"cases": {}, "children": {}, "cents": 0, "audit": {}}
    if table_exists(conn,"cases"):
        cols = {r[1] for r in conn.execute("PRAGMA table_info(cases)")}
        projection = "amount" if "amount" in cols else "NULL"
        for cid,raw,projected in conn.execute("SELECT id,data_json,"+projection+" FROM cases"):
            case = json.loads(raw)
            if not isinstance(case,dict):
                raise MigrationSafetyError("Invalid case record")
            cents = case_total_cents(case)
            result["cents"] += cents
            # Exact raw values are protected, including ambiguous legacy amount strings.
            report = case.get("report_data")
            nested = {k:report.get(k) for k in FINANCIAL} if isinstance(report,dict) else {}
            result["cases"][cid] = (
                json.dumps({k:case.get(k) for k in FINANCIAL},sort_keys=True),
                json.dumps(nested,sort_keys=True),cents, projected,
                {str(n["id"]):n.get("text",n.get("body")) for n in (case.get("workspace_notes") or []) if isinstance(n,dict) and n.get("id")},
                {str(a["id"]) for a in (case.get("workspace_attachments") or []) if isinstance(a,dict) and a.get("id")}
            )
    for table in CHILDREN:
        if table_exists(conn,table):
            result["children"][table] = set(tuple(r) for r in conn.execute("SELECT id,case_id FROM "+table))
    if table_exists(conn,"financial_audit"):
        result["audit"] = {r[0]:tuple(r) for r in conn.execute("SELECT id,case_id,event,before_json,after_json,created_at,actor_id,source FROM financial_audit")}
    if table_exists(conn,"case_recycle_bin"):
        result["recycle"] = {r[0]:tuple(r) for r in conn.execute("SELECT id,case_id,snapshot_json,sha256,deleted_at,actor_id,actor_name FROM case_recycle_bin")}
    return result

def validate(before, after):
    old,new = before["cases"],after["cases"]
    if not old.keys() <= new.keys():
        raise MigrationSafetyError("Migration would remove existing cases")
    for cid,prior in old.items():
        current = new[cid]
        if prior[:3] != current[:3]:
            raise MigrationSafetyError("Migration would change existing financial values")
        if prior[3] is not None and str(prior[3]).strip() and prior[3] != current[3]:
            raise MigrationSafetyError("Migration would change stored cost projection")
        if any(current[4].get(k)!=v or k not in current[4] for k,v in prior[4].items()):
            raise MigrationSafetyError("Migration would remove or change case notes")
        if not prior[5] <= current[5]:
            raise MigrationSafetyError("Migration would remove attachment references")
    for table,ids in before["children"].items():
        if not ids <= after["children"].get(table,set()):
            raise MigrationSafetyError("Migration would remove normalized case records")
    for key,record in before["audit"].items():
        if after["audit"].get(key)!=record:
            raise MigrationSafetyError("Migration would alter financial audit history")
    for key,record in before.get("recycle",{}).items():
        if after.get("recycle",{}).get(key)!=record:
            raise MigrationSafetyError("Migration would alter recycle bin records")
    if after["cents"] < before["cents"]:
        raise MigrationSafetyError("Migration would reduce financial totals")
    return {"cases_before":len(old),"cases_after":len(new),"cents_before":before["cents"],"cents_after":after["cents"]}

def check_integrity(conn):
    if [tuple(r) for r in conn.execute("PRAGMA integrity_check")] != [("ok",)]:
        raise MigrationSafetyError("Database integrity check failed")
    # Existing historical FK violations may be present; compare them across migration separately.

def rehearsal(data_dir):
    """Run the actual storage initializer on an isolated WAL-consistent database copy."""
    from backup_start import snapshot
    from backend.storage import db
    data_dir=Path(data_dir)
    with tempfile.TemporaryDirectory(prefix="kurtex-migration-") as folder:
        target=Path(folder)
        source=data_dir/"kurtex.sqlite3"
        if not source.is_file():
            raise MigrationSafetyError("Production database missing")
        snapshot(source,target/"kurtex.sqlite3")
        for name in LEGACY:
            if (data_dir/name).is_file():
                shutil.copyfile(data_dir/name,target/name)
        marker=data_dir/".kurtex-db-initialized"
        if marker.exists():
            (target/marker.name).touch()
        with closing(sqlite3.connect(target/"kurtex.sqlite3")) as conn:
            before=capture(conn)
            fk_before=set(tuple(r) for r in conn.execute("PRAGMA foreign_key_check"))
        conn=None
        try:
            conn,_=db._ensure_ready(target,force_migrations=True)
            check_integrity(conn)
            fk_after=set(tuple(r) for r in conn.execute("PRAGMA foreign_key_check"))
            if not fk_after <= fk_before:
                raise MigrationSafetyError("Migration introduced foreign key violations")
            result=validate(before,capture(conn))
            print("[MIGRATION SAFETY] REHEARSAL PASSED",result,flush=True)
            return result
        finally:
            if conn is not None:
                conn.close()
            db._INITIALIZED_DBS.discard(str((target/"kurtex.sqlite3").resolve()))
