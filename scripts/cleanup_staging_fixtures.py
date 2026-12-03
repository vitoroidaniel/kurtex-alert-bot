"""Staging-only cleanup for explicitly generated records; dry-run by default.

Does not remove files, real reports, manually-entered test cases, or old backups.
Apply requires a verified off-volume SQLite snapshot and uses one transaction.
"""
import argparse
import json
import os
from pathlib import Path
import tempfile
import uuid

PREFIXES = ("stg-load-v1-","stg-capacity-v2-")
DATASETS = {"staging-load-v1","staging-capacity-v2"}


def synthetic_case(case_id, raw):
    return (isinstance(raw,dict) and raw.get("id")==case_id
            and case_id.startswith(PREFIXES)
            and raw.get("synthetic_dataset") in DATASETS)


def guard():
    if (os.getenv("RAILWAY_PROJECT_ID"),os.getenv("RAILWAY_ENVIRONMENT_ID"),
        os.getenv("DATA_DIR")) != ("b34e4565-81c2-4626-acd4-8437ef1dc77f",
                                 "2af7bf16-bac3-463f-a080-1fbd2148ee22","/app/data"):
        raise RuntimeError("Refusing cleanup outside Kurtex Staging")


def plan(conn):
    cases = set()
    users = set()
    retained = set()
    for uid,extra in conn.execute("SELECT id,extra_json FROM users"):
        if json.loads(extra or "{}").get("synthetic_staging") is True:
            users.add(str(uid))
    for cid,payload in conn.execute("SELECT id,data_json FROM cases"):
        case = json.loads(payload)
        if synthetic_case(cid,case):
            cases.add(cid)
            continue
        # If a genuine record references a fixture identity, do not remove that
        # identity automatically. Keep it for manual reconciliation.
        serialized = json.dumps(case,ensure_ascii=False)
        retained.update(uid for uid in users if uid in serialized)
    return cases,users-retained,retained


def clean(conn):
    cases,users,retained = plan(conn)
    conn.execute("CREATE TEMP TABLE cleanup_cases(id TEXT PRIMARY KEY)")
    conn.executemany("INSERT INTO cleanup_cases VALUES (?)",((cid,) for cid in cases))
    conn.execute("CREATE TEMP TABLE cleanup_users(id TEXT PRIMARY KEY)")
    conn.executemany("INSERT INTO cleanup_users VALUES (?)",((uid,) for uid in users))
    for table in ("case_notes","case_attachments","case_events","workspace_move_receipts","workspace_presence"):
        conn.execute("DELETE FROM "+table+" WHERE case_id IN (SELECT id FROM cleanup_cases)")
    conn.execute("DELETE FROM active_alerts WHERE alert_id IN (SELECT id FROM cleanup_cases)")
    for nid,payload in conn.execute("SELECT id,data_json FROM notifications").fetchall():
        item = json.loads(payload)
        if isinstance(item,dict) and str(item.get("case_id") or "") in cases:
            conn.execute("DELETE FROM notifications WHERE id=?",(nid,))
    conn.execute("DELETE FROM cases WHERE id IN (SELECT id FROM cleanup_cases)")
    # Retain identities that might own non-case records; remove only their
    # temporary presence. Actual account removal requires cross-store audit.
    conn.execute("DELETE FROM workspace_presence WHERE CAST(user_id AS TEXT) IN (SELECT id FROM cleanup_users)")
    for uid,payload in conn.execute("SELECT user_id,data_json FROM preferences").fetchall():
        data = json.loads(payload)
        if not isinstance(data,dict):
            continue
        before = json.dumps(data,sort_keys=True)
        if isinstance(data.get("case_reads"),dict):
            for cid in cases:
                data["case_reads"].pop(cid,None)
        board = data.get("workspace_board")
        if isinstance(board,dict) and isinstance(board.get("watchlist_ids"),list):
            board["watchlist_ids"]=[cid for cid in board["watchlist_ids"] if cid not in cases]
        if before!=json.dumps(data,sort_keys=True):
            conn.execute("UPDATE preferences SET data_json=? WHERE user_id=?",(json.dumps(data),uid))
    for key,payload in conn.execute("SELECT key,data_json FROM kv_state WHERE key IN ('workspace_card_order','workspace_manual_order_v1','workspace_deleted_records')").fetchall():
        data=json.loads(payload)
        if key in ("workspace_card_order","workspace_manual_order_v1") and isinstance(data,dict):
            data={k:[cid for cid in ids if cid not in cases] if isinstance(ids,list) else ids for k,ids in data.items()}
        elif key=="workspace_deleted_records" and isinstance(data,list):
            data=[item for item in data if not isinstance(item,dict) or item.get("case_id") not in cases]
        conn.execute("UPDATE kv_state SET data_json=?,version=version+1 WHERE key=?",(json.dumps(data),key))
    for key in ("cases_version","workspace_presence_version"):
        conn.execute("""INSERT INTO meta(key,value) VALUES (?,'1')
            ON CONFLICT(key) DO UPDATE SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT)""",(key,))
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("Foreign key reconciliation failed")
    if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
        raise RuntimeError("Database integrity check failed")
    return {"removed_cases":len(cases),"synthetic_accounts_pending_review":len(users),
            "synthetic_accounts_with_real_case_references":len(retained)}


def backup(source):
    from scripts.backup_sqlite import snapshot
    from backend.storage.object_rehearsal import client,fingerprint
    with tempfile.TemporaryDirectory(prefix="kurtex-cleanup-") as tmp:
        path=Path(tmp)/"before-cleanup.sqlite3"
        snapshot(source,path)
        with path.open("rb") as f:
            sha,size=fingerprint(f)
            f.seek(0)
            key="backups/staging-cleanup/"+uuid.uuid4().hex+"/"+sha+".sqlite3"
            s3,bucket=client()
            s3.upload_fileobj(f,bucket,key)
        body=s3.get_object(Bucket=bucket,Key=key)["Body"]
        try:
            remote_sha,remote_size=fingerprint(body)
        finally:
            body.close()
        if (sha,size)!=(remote_sha,remote_size):
            raise RuntimeError("Backup verification failed")
    return key


def clean_workload_lists(conn, users):
    """Only remove exact workload-created lists with no real author activity."""
    targets = []
    for lid,name,owner in conn.execute("SELECT id,name,created_by FROM lists"):
        if name not in {"SIM Load Test 1","SIM Load Test 2","SIM Load Test 3"} or str(owner) not in users:
            continue
        authors = [str(r[0]) for r in conn.execute("SELECT updated_by FROM entries WHERE list_id=?",(lid,))]
        authors += [str(r[0]) for r in conn.execute("SELECT actor FROM entry_audit WHERE list_id=?",(lid,))]
        if all(actor in users for actor in authors):
            targets.append(lid)
    return targets


def clean_workload_chats(conn, users):
    updates = []
    for uid,payload in conn.execute("SELECT id,chats FROM users"):
        if str(uid) not in users:
            continue
        chats=json.loads(payload)
        if not isinstance(chats,list):
            raise ValueError("Invalid AI chat store")
        retained=[chat for chat in chats if not (isinstance(chat,dict) and
                  str(chat.get("title") or "").startswith("SIM workload "))]
        if len(retained)!=len(chats):
            updates.append((uid,retained,len(chats)-len(retained)))
    return updates


def cleanup_secondary(root, users):
    """Independent transactions with independently verified backups."""
    import sqlite3
    from contextlib import closing
    result = {"removed_workload_lists":0,"removed_workload_chats":0}
    paths = [(Path(os.getenv("KURTEX_LISTS_DB") or root/"kurtex-smart-lists.sqlite3"),"lists"),
             (root/"ai_chats.sqlite3","chats")]
    for path,kind in paths:
        path=path.resolve()
        if root.resolve() not in path.parents:
            raise ValueError("Secondary store outside staging volume")
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path,timeout=15,isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                targets=clean_workload_lists(conn,users) if kind=="lists" else clean_workload_chats(conn,users)
                if not targets:
                    conn.execute("COMMIT")
                    continue
                backup(path)
                if kind=="lists":
                    for lid in targets:
                        for table in ("entries","entry_audit","list_appearance"):
                            conn.execute("DELETE FROM "+table+" WHERE list_id=?",(lid,))
                        conn.execute("DELETE FROM lists WHERE id=?",(lid,))
                    result["removed_workload_lists"]=len(targets)
                else:
                    for uid,retained,count in targets:
                        conn.execute("UPDATE users SET chats=? WHERE id=?",(json.dumps(retained),uid))
                        result["removed_workload_chats"]+=count
                if conn.execute("PRAGMA foreign_key_check").fetchone() or conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                    raise RuntimeError("Secondary store integrity check failed")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    return result


def run(*, apply=False):
    guard()
    from backend.storage import db
    root=Path("/app/data")
    if not apply:
        with db.read_conn(root) as conn:
            cases,users,retained=plan(conn)
            return {"dry_run":True,"generated_cases":len(cases),"synthetic_accounts":len(users)+len(retained)}
    # Holding the main SQLite writer lock prevents another process mutating
    # records between the verified off-volume snapshot and cleanup.
    with db.write_tx(root) as conn:
        cases,users,retained=plan(conn)
        result={"dry_run":False,"removed_cases":0,
                "synthetic_accounts_pending_review":len(users),
                "synthetic_accounts_with_real_case_references":len(retained)}
        if cases:
            key=backup(root/"kurtex.sqlite3")
            result.update(clean(conn),backup_key=key)
    result.update(cleanup_secondary(root,users|retained))
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    try:
        print(json.dumps(run(apply=args.apply)),flush=True)
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}),flush=True)
        raise SystemExit(1) from None


if __name__=="__main__":
    main()
