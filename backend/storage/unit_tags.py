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


def flush(conn):
    pending = conn.execute("""SELECT c.id,c.unit_number,c.data_json
        FROM unit_tag_pending p JOIN cases c ON c.id=p.case_id""").fetchall()
    if not pending:
        return
    for row in pending:
        cid, value = _source(row)
        conn.execute("DELETE FROM case_units WHERE case_id=?", (cid,))
        conn.executemany("INSERT INTO case_units VALUES(?,?,?,?)", _rows(cid, value))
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
