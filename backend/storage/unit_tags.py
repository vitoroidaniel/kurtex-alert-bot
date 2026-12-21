"""Rebuildable unit index. The original cases table stays authoritative."""
from contextlib import closing
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile

log = logging.getLogger(__name__)
_TOKEN = re.compile(r"#?\s*([a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*)")


def unit_tags(value):
    raw = str(value if value is not None else "").strip()
    if not raw:
        return []
    result = []
    for part in re.split(r"[+,/]", raw):
        match = _TOKEN.fullmatch(part.strip())
        if not match or not any(c.isdigit() for c in match[1]):
            return [raw]
        result.append(match[1].upper())
    return list(dict.fromkeys(result))


def has_unit(value, unit):
    key = str(unit).strip().lstrip("#").strip().lower()
    return bool(key) and (str(value or "").strip().lower() == key or any(
        tag.lstrip("#").strip().lower() == key for tag in unit_tags(value)))


def _source(row):
    cid, column, data = row
    try:
        raw = json.loads(data).get("unit_number")
    except (TypeError, ValueError, AttributeError):
        raw = None
    return cid, str(raw if raw is not None and str(raw).strip() else column or "")


def _rows(cid, value):
    return [(cid, i, tag, value) for i, tag in enumerate(unit_tags(value))]



EQUIPMENT = {"truck", "trailer", "reefer"}


def equipment_map(case):
    """Use explicit choices. A legacy case type is reliable only for a single unit."""
    tags = unit_tags(case.get("unit_number"))
    legacy = str(case.get("vehicle_type") or "").lower()
    try:
        pairs = json.loads(case.get("unit_equipment") or "[]")
        values = {number: kind for number, kind in pairs if isinstance(number, str) and kind in EQUIPMENT | {""}}
    except (ValueError, TypeError):
        values = {}
    return {tag: values.get(tag, legacy if len(tags) == 1 and legacy in EQUIPMENT else "")
            for tag in tags}


def validate_unit_edit(case, fields):
    raw = fields.get("unit_number", case.get("unit_number"))
    tags = unit_tags(raw)
    if "unit_number" in fields:
        parts = re.split(r"[+,/]", str(raw or ""))
        if not tags or any(not part.strip() for part in parts):
            raise ValueError("Keep at least one valid unit number.")
        if len({part.strip().lstrip("#").strip().upper() for part in parts}) != len(parts):
            raise ValueError("Each unit can appear only once.")
    if "unit_equipment" not in fields:
        # Older clients may edit only one of the two legacy fields.
        if case.get("unit_equipment") and ("vehicle_type" in fields or "unit_number" in fields):
            previous = equipment_map(case)
            if len(tags) == 1 and "vehicle_type" in fields:
                previous[tags[0]] = fields["vehicle_type"]
            fields["unit_equipment"] = json.dumps([[t, previous.get(t, "")] for t in tags], separators=(",", ":"))
        return
    try:
        pairs = json.loads(fields["unit_equipment"])
        valid = (bool(tags) and isinstance(pairs, list) and len(pairs) == len(tags)
                 and all(isinstance(pair, list) and len(pair) == 2 and pair[0] == tag
                         and isinstance(pair[1], str) and pair[1] in EQUIPMENT | {""}
                         for tag, pair in zip(tags, pairs)))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("Check the unit numbers and equipment choices.")
    if len(tags) == 1 and pairs[0][1]:
        fields["vehicle_type"] = pairs[0][1]


def _project_equipment(conn, cid, data):
    try:
        case = json.loads(data)
    except (ValueError, TypeError):
        return
    if isinstance(case, dict):
        conn.executemany("UPDATE case_units SET equipment_type=? WHERE case_id=? AND unit_number=?",
                         [(kind, cid, tag) for tag, kind in equipment_map(case).items() if kind])


def install_equipment(conn, path, fresh=False):
    if conn.execute("SELECT 1 FROM meta WHERE key='unit_equipment_v1'").fetchone():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM meta WHERE key='unit_equipment_v1'").fetchone():
            conn.rollback()
            return
        query = "SELECT case_id,position,unit_number,source_text FROM case_units ORDER BY case_id,position"
        before = [tuple(r) for r in conn.execute(query)]
        if before and not fresh:
            _snapshot(path.resolve())
        conn.execute("ALTER TABLE case_units ADD COLUMN equipment_type TEXT NOT NULL DEFAULT ''")
        for cid, data in conn.execute("SELECT id,data_json FROM cases"):
            _project_equipment(conn, cid, data)
        if before != [tuple(r) for r in conn.execute(query)]:
            raise ValueError("Unit associations changed during equipment upgrade")
        conn.execute("INSERT INTO meta VALUES('unit_equipment_v1','1')")
        conn.commit()
        log.warning("Equipment column verified: %d unit associations preserved", len(before))
    except BaseException:
        conn.rollback()
        raise


def flush(conn):
    pending = conn.execute("""SELECT c.id,c.unit_number,c.data_json
        FROM unit_tag_pending p JOIN cases c ON c.id=p.case_id""").fetchall()
    if not pending:
        return
    has_equipment = conn.execute("SELECT 1 FROM meta WHERE key='unit_equipment_v1'").fetchone()
    for row in pending:
        cid, value = _source(row)
        conn.execute("DELETE FROM case_units WHERE case_id=?", (cid,))
        conn.executemany("INSERT INTO case_units(case_id,position,unit_number,source_text) VALUES(?,?,?,?)", _rows(cid, value))
        if has_equipment:
            _project_equipment(conn, cid, row[2])
    conn.execute("DELETE FROM unit_tag_pending")


def _snapshot(path):
    # Separate reader sees the committed state while the writer holds BEGIN IMMEDIATE.
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as src:
        size = src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0]
        if shutil.disk_usage(path.parent).free < 2 * size + 64 * 1024**2:
            raise OSError("Insufficient space for unit migration backup")
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".before-unit-tags-", suffix=".sqlite3")
        os.close(fd)
        try:
            with closing(sqlite3.connect(tmp)) as dest:
                src.backup(dest)
            with closing(sqlite3.connect(tmp)) as restored:
                if restored.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Unit snapshot failed integrity check")
                query = "SELECT id,unit_number FROM cases ORDER BY id"
                if src.execute(query).fetchall() != restored.execute(query).fetchall():
                    raise ValueError("Unit snapshot mismatch")
        except BaseException:
            os.unlink(tmp)
            raise


def install(conn, path):
    fresh = not conn.execute("SELECT 1 FROM meta WHERE key='unit_tags_v1'").fetchone()
    _install_tags(conn, path)
    install_equipment(conn, path, fresh)


def _install_tags(conn, path):
    if conn.execute("SELECT 1 FROM meta WHERE key='unit_tags_v1'").fetchone():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM meta WHERE key='unit_tags_v1'").fetchone():
            conn.rollback()
            return
        sources = [_source(r) for r in conn.execute("SELECT id,unit_number,data_json FROM cases ORDER BY id")]
        rows = [r for cid, raw in sources for r in _rows(cid, raw)]
        multi = sum(len(unit_tags(raw)) > 1 for _, raw in sources)
        if sources:
            _snapshot(path.resolve())
        conn.execute("""CREATE TABLE case_units(
            case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
            position INTEGER NOT NULL, unit_number TEXT NOT NULL COLLATE NOCASE,
            source_text TEXT NOT NULL, PRIMARY KEY(case_id,position))""")
        conn.execute("CREATE INDEX case_units_lookup ON case_units(unit_number,case_id)")
        conn.execute("""CREATE TABLE unit_tag_pending(
            case_id TEXT PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE)""")
        conn.execute("""CREATE TABLE unit_number_history(
            case_id TEXT NOT NULL, original TEXT, replacement TEXT,
            changed_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TRIGGER unit_number_history_update AFTER UPDATE OF unit_number ON cases
            WHEN OLD.unit_number IS NOT NEW.unit_number
            BEGIN INSERT INTO unit_number_history(case_id,original,replacement)
            VALUES(OLD.id, OLD.unit_number, NEW.unit_number); END""")
        for action, event in (("insert","INSERT"), ("update","UPDATE OF unit_number,data_json")):
            conn.execute(f"""CREATE TRIGGER unit_tags_{action} AFTER {event} ON cases
                BEGIN INSERT INTO unit_tag_pending(case_id) VALUES(NEW.id)
                ON CONFLICT(case_id) DO NOTHING; END""")
        conn.executemany("INSERT INTO case_units VALUES(?,?,?,?)", rows)
        actual = [tuple(r) for r in conn.execute("SELECT * FROM case_units ORDER BY case_id,position")]
        if actual != rows or any(raw.strip() and not unit_tags(raw) for _, raw in sources):
            raise ValueError("Unit index reconciliation failed")
        conn.execute("INSERT INTO meta(key,value) VALUES('unit_tags_v1',?)", (str(len(rows)),))
        conn.commit()
        log.warning("Unit tags verified: cases=%d multi=%d tags=%d", len(sources), multi, len(rows))
    except BaseException:
        conn.rollback()
        raise
