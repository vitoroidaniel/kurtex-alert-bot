"""Exact Case View changes. Called inside the existing authorized case transaction."""
import json
import logging
import secrets
import sqlite3
import threading
import time
from contextlib import closing

log = logging.getLogger(__name__)
GROUPS = {
    "units": ("unit_number", "unit_equipment", "vehicle_type"),
    "costs": ("expenses", "amount", "shop_info"),
    "driver": ("report_driver",),
    "group": ("group_name",),
    "issue": ("issue_text",),
    "category": ("issue_category", "issue_category_source"),
}


def snapshot(case):
    result = {}
    for name, keys in GROUPS.items():
        values = {key: case.get(key) if case.get(key) is not None else
                  ([] if key == "expenses" else "") for key in keys}
        if name == "costs" and not values["amount"] and case.get("repair_amount"):
            values["amount"] = str(case["repair_amount"])
        result[name] = values
    return result


def record(conn, case, before, actor, now):
    after = snapshot(case)
    diff = {name: {"before": old, "after": after[name]}
            for name, old in before.items() if old != after[name]}
    if not diff:
        return None
    conn.execute("""CREATE TABLE IF NOT EXISTS case_field_versions(
        id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
        actor_id TEXT NOT NULL, created_at TEXT NOT NULL, changes_json TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS case_versions_by_case ON case_field_versions(case_id)")
    key = secrets.token_hex(16)
    conn.execute("INSERT INTO case_field_versions VALUES(?,?,?,?,?)",
                 (key, case["id"], str(actor["id"]), now, json.dumps(diff, ensure_ascii=False)))
    return key


def read(conn, case_id, version, viewer_id, can_view_history):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_field_versions'").fetchone():
        return None
    row = conn.execute("SELECT actor_id,changes_json FROM case_field_versions WHERE case_id=? AND id=?",
                       (case_id, version)).fetchone()
    if not row or (not can_view_history and row[0] != str(viewer_id)):
        return None
    return json.loads(row[1])


def check(conn):
    """Read one consistent snapshot. No repairs or writes."""
    from backend.storage.unit_tags import _source, unit_tags, equipment_map
    if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
        raise ValueError("SQLite quick_check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Foreign key mismatch")
    actual = {}
    for cid, unit, kind in conn.execute(
            "SELECT case_id,unit_number,equipment_type FROM case_units ORDER BY case_id,position"):
        actual.setdefault(cid, []).append((unit, kind))
    mismatches = total = 0
    for row in conn.execute("SELECT id,unit_number,data_json FROM cases"):
        cid, value = _source(row)
        case = json.loads(row[2])
        kinds = equipment_map(case)
        expected = [(tag, kinds.get(tag, "")) for tag in unit_tags(value)]
        mismatches += actual.pop(cid, []) != expected
        total += 1
    return total, mismatches + len(actual)


_lock = threading.Lock()
_next_check = {}


def schedule(path):
    """Run at most once per six hours during use. Never hold up a case request."""
    now = time.monotonic()
    with _lock:
        if now < _next_check.get(path, 0):
            return
        _next_check[path] = now + 21600

    def worker():
        try:
            import fcntl
            with path.with_name(".case-check.lock").open("a+") as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                guard.seek(0)
                age = time.time() - float(guard.read().strip() or 0)
                if 0 <= age < 21600:
                    return
                with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)) as conn:
                    conn.execute("BEGIN")
                    total, bad = check(conn)
                if bad:
                    log.error("Case consistency: %d unit mismatches in %d cases", bad, total)
                else:
                    log.info("Case consistency verified for %d cases", total)
                guard.seek(0)
                guard.truncate()
                guard.write(str(time.time()))
        except Exception:
            log.exception("Background case consistency check failed")
    threading.Thread(target=worker, name="case-consistency", daemon=True).start()
