"""SQLite-backed Parts Manual catalog with high-accuracy fuzzy & OEM cross-reference search."""
from __future__ import annotations

from difflib import SequenceMatcher
import json
import re
import threading
import time
import uuid
from backend.storage.db import db_path_for, read_conn, write_tx

CATEGORIES = ("air", "brakes", "engine", "electrical", "aftertreatment", "reefer", "trailer", "other")
EQUIPMENT_TYPES = ("", "truck", "trailer", "reefer", "all")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS parts_manual_items (
        id TEXT PRIMARY KEY,
        part_number TEXT NOT NULL DEFAULT '',
        part_number_norm TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL,
        manufacturer TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'other',
        equipment_type TEXT NOT NULL DEFAULT '',
        related_context TEXT NOT NULL DEFAULT '',
        estimated_price TEXT NOT NULL DEFAULT '',
        price_quotes_json TEXT NOT NULL DEFAULT '[]',
        location TEXT NOT NULL DEFAULT '',
        oem_numbers_json TEXT NOT NULL DEFAULT '[]',
        compatibility TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        how_it_works TEXT NOT NULL DEFAULT '',
        symptoms_json TEXT NOT NULL DEFAULT '[]',
        checks_json TEXT NOT NULL DEFAULT '[]',
        recommended_action TEXT NOT NULL DEFAULT '',
        specs_json TEXT NOT NULL DEFAULT '[]',
        photos_json TEXT NOT NULL DEFAULT '[]',
        sources_json TEXT NOT NULL DEFAULT '[]',
        keywords TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '',
        created_by_name TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_parts_manual_cat ON parts_manual_items(category, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_parts_manual_pn ON parts_manual_items(part_number_norm)",
    """CREATE TABLE IF NOT EXISTS parts_manual_import_lock (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        lock_token TEXT NOT NULL,
        actor_id TEXT NOT NULL DEFAULT '',
        actor_name TEXT NOT NULL DEFAULT '',
        source_name TEXT NOT NULL DEFAULT '',
        total INTEGER NOT NULL DEFAULT 0,
        processed INTEGER NOT NULL DEFAULT 0,
        imported INTEGER NOT NULL DEFAULT 0,
        started_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0
    )""",
)

_INIT_LOCK = threading.Lock()
_INIT_PATHS: set[str] = set()


def init() -> None:
    path = str(db_path_for())
    if path in _INIT_PATHS:
        return
    with _INIT_LOCK:
        if path in _INIT_PATHS:
            return
        with write_tx() as db:
            for stmt in SCHEMA:
                db.execute(stmt)
            cols = {r[1] for r in db.execute("PRAGMA table_info(parts_manual_items)").fetchall()}
            if "equipment_type" not in cols:
                db.execute("ALTER TABLE parts_manual_items ADD COLUMN equipment_type TEXT NOT NULL DEFAULT ''")
            if "related_context" not in cols:
                db.execute("ALTER TABLE parts_manual_items ADD COLUMN related_context TEXT NOT NULL DEFAULT ''")
            if "estimated_price" not in cols:
                db.execute("ALTER TABLE parts_manual_items ADD COLUMN estimated_price TEXT NOT NULL DEFAULT ''")
            if "price_quotes_json" not in cols:
                db.execute("ALTER TABLE parts_manual_items ADD COLUMN price_quotes_json TEXT NOT NULL DEFAULT '[]'")
        _INIT_PATHS.add(path)


from backend.core.parts_manual_rules import (
    normalize_part_number, _clean_text, _clean_multiline, _clean_str_list, _clean_specs, _safe_http_url, _clean_photos, _clean_sources, _clean_price_quotes, clean_payload, _row_to_dict, _score_part
)


def list_parts(q: str = "", category: str = "all") -> list[dict]:
    init()
    cat = (category or "all").strip().lower()
    with read_conn() as db:
        if cat and cat != "all" and cat in CATEGORIES:
            rows = db.execute(
                "SELECT * FROM parts_manual_items WHERE category=? ORDER BY created_at DESC, rowid DESC, name ASC",
                (cat,),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM parts_manual_items ORDER BY created_at DESC, rowid DESC, name ASC"
            ).fetchall()
    items = [_row_to_dict(r) for r in rows]
    query = (q or "").strip()
    if not query:
        return items
    scored = []
    for item in items:
        sc = _score_part(item, query)
        if sc > 0:
            scored.append((sc, item))
    scored.sort(key=lambda pair: (-pair[0], pair[1].get("created_at") or ""), reverse=False)
    return [item for _, item in scored]


def get_part(part_id: str) -> dict | None:
    init()
    with read_conn() as db:
        row = db.execute("SELECT * FROM parts_manual_items WHERE id=?", (part_id,)).fetchone()
    return _row_to_dict(row) if row else None


def find_existing_part(part_number: str) -> dict | None:
    """Return existing catalog entry matching part_number by primary part_number_norm or OEM cross-reference."""
    norm = normalize_part_number(part_number)
    if len(norm) < 3:
        return None
    init()
    with read_conn() as db:
        row = db.execute("SELECT * FROM parts_manual_items WHERE part_number_norm=? LIMIT 1", (norm,)).fetchone()
        if row:
            return _row_to_dict(row)
        rows = db.execute("SELECT * FROM parts_manual_items").fetchall()
    for r in rows:
        item = _row_to_dict(r)
        for oem in item.get("oem_numbers") or []:
            if normalize_part_number(oem) == norm:
                return item
    return None


def create_part(body: dict, actor_id: str = "", actor_name: str = "", *, import_job=None) -> dict | None:
    init()
    data = clean_payload(body)
    pid = uuid.uuid4().hex[:16]
    with write_tx() as db:
        if import_job:
            job_id, lease, requested_pn = import_job
            job=db.execute("SELECT 1 FROM parts_import_jobs WHERE id=? AND lease=? AND lease_until>? AND status='running'",(job_id,lease,time.time())).fetchone()
            if not job:
                raise ValueError("Import worker lease expired")
            codes={normalize_part_number(requested_pn),data["part_number_norm"]} - {""}
            for row in db.execute("SELECT part_number_norm,oem_numbers_json FROM parts_manual_items"):
                existing={row["part_number_norm"]}
                try:
                    existing.update(normalize_part_number(x) for x in json.loads(row["oem_numbers_json"] or "[]"))
                except (TypeError,ValueError):
                    pass
                if codes & existing:
                    return None
        db.execute(
            """INSERT INTO parts_manual_items (
                id, part_number, part_number_norm, name, manufacturer, category,
                equipment_type, related_context, estimated_price, price_quotes_json, location,
                oem_numbers_json, compatibility, summary, how_it_works,
                symptoms_json, checks_json, recommended_action,
                specs_json, photos_json, sources_json, keywords,
                created_by, created_by_name
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                pid, data["part_number"], data["part_number_norm"], data["name"],
                data["manufacturer"], data["category"],
                data["equipment_type"], data["related_context"], data["estimated_price"],
                json.dumps(data["price_quotes"]), data["location"],
                json.dumps(data["oem_numbers"]), data["compatibility"],
                data["summary"], data["how_it_works"],
                json.dumps(data["symptoms"]), json.dumps(data["checks"]),
                data["recommended_action"], json.dumps(data["specs"]),
                json.dumps(data["photos"]), json.dumps(data["sources"]),
                data["keywords"], str(actor_id or ""), str(actor_name or "")[:100],
            ),
        )
    return get_part(pid)


def update_part(part_id: str, body: dict) -> dict | None:
    init()
    existing = get_part(part_id)
    if not existing:
        return None
    merged = {**existing, **(body or {})}
    data = clean_payload(merged)
    with write_tx() as db:
        db.execute(
            """UPDATE parts_manual_items SET
                part_number=?, part_number_norm=?, name=?, manufacturer=?, category=?,
                equipment_type=?, related_context=?, estimated_price=?, price_quotes_json=?, location=?,
                oem_numbers_json=?, compatibility=?, summary=?, how_it_works=?,
                symptoms_json=?, checks_json=?, recommended_action=?,
                specs_json=?, photos_json=?, sources_json=?, keywords=?,
                updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (
                data["part_number"], data["part_number_norm"], data["name"],
                data["manufacturer"], data["category"],
                data["equipment_type"], data["related_context"], data["estimated_price"],
                json.dumps(data["price_quotes"]), data["location"],
                json.dumps(data["oem_numbers"]), data["compatibility"],
                data["summary"], data["how_it_works"],
                json.dumps(data["symptoms"]), json.dumps(data["checks"]),
                data["recommended_action"], json.dumps(data["specs"]),
                json.dumps(data["photos"]), json.dumps(data["sources"]),
                data["keywords"], part_id,
            ),
        )
    return get_part(part_id)


def delete_part(part_id: str) -> bool:
    init()
    with write_tx() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_manual_photos'").fetchone():
            db.execute("DELETE FROM parts_manual_photos WHERE part_id=?", (part_id,))
        cur = db.execute("DELETE FROM parts_manual_items WHERE id=?", (part_id,))
        return cur.rowcount > 0


IMPORT_LOCK_TTL_SECS = 90.0


def _public_lock(row) -> dict:
    return {
        "actor_id": row["actor_id"],
        "actor_name": row["actor_name"] or "Another user",
        "source_name": row["source_name"] or "Parts List",
        "total": int(row["total"] or 0),
        "processed": int(row["processed"] or 0),
        "imported": int(row["imported"] or 0),
        "started_at": float(row["started_at"] or 0),
        "updated_at": float(row["updated_at"] or 0),
    }


def get_import_lock(ttl_secs: float = IMPORT_LOCK_TTL_SECS) -> dict | None:
    """Return active non-expired bulk import lock info (without token), or None."""
    init()
    now = time.time()
    with read_conn() as db:
        row = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
    if not row:
        return None
    if now - float(row["updated_at"] or 0) > ttl_secs:
        return None
    return _public_lock(row)


def acquire_import_lock(
    actor_id: str,
    actor_name: str,
    source_name: str = "",
    total: int = 0,
    ttl_secs: float = IMPORT_LOCK_TTL_SECS,
) -> tuple[bool, str, dict]:
    """Atomically acquire the cross-user Parts Manual import lock. Returns (acquired, token, public_info)."""
    init()
    now = time.time()
    token = uuid.uuid4().hex
    with write_tx() as db:
        row = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
        if row and (now - float(row["updated_at"] or 0) <= ttl_secs):
            return False, "", _public_lock(row)
        db.execute(
            """INSERT INTO parts_manual_import_lock (
                id, lock_token, actor_id, actor_name, source_name,
                total, processed, imported, started_at, updated_at
            ) VALUES (1,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                lock_token=excluded.lock_token,
                actor_id=excluded.actor_id,
                actor_name=excluded.actor_name,
                source_name=excluded.source_name,
                total=excluded.total,
                processed=excluded.processed,
                imported=excluded.imported,
                started_at=excluded.started_at,
                updated_at=excluded.updated_at""",
            (
                token,
                str(actor_id or "")[:64],
                _clean_text(actor_name, 80) or "Agent",
                _clean_text(source_name, 90) or "Parts List",
                max(0, int(total or 0)),
                0,
                0,
                now,
                now,
            ),
        )
        new_row = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
    return True, token, _public_lock(new_row)


def verify_and_touch_import_lock(
    lock_token: str,
    processed: int | None = None,
    imported: int | None = None,
    ttl_secs: float = IMPORT_LOCK_TTL_SECS,
) -> tuple[bool, dict | None]:
    """Ensure no other user holds the active import lock; if caller holds it, refresh heartbeat & counters."""
    init()
    now = time.time()
    tok = str(lock_token or "").strip()
    with write_tx() as db:
        row = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
        if not row or (now - float(row["updated_at"] or 0) > ttl_secs):
            return True, None
        if not tok or row["lock_token"] != tok:
            return False, _public_lock(row)
        new_proc = int(processed) if processed is not None else int(row["processed"] or 0)
        new_imp = int(imported) if imported is not None else int(row["imported"] or 0)
        db.execute(
            "UPDATE parts_manual_import_lock SET processed=?, imported=?, updated_at=? WHERE id=1 AND lock_token=?",
            (max(0, new_proc), max(0, new_imp), now, tok),
        )
        updated = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
    return True, _public_lock(updated)


def release_import_lock(lock_token: str = "", actor_id: str = "") -> bool:
    """Release the active import lock if lock_token matches (or actor_id matches when token omitted)."""
    init()
    tok = str(lock_token or "").strip()
    aid = str(actor_id or "").strip()
    with write_tx() as db:
        if tok:
            cur = db.execute("DELETE FROM parts_manual_import_lock WHERE id=1 AND lock_token=?", (tok,))
            return cur.rowcount > 0
        if aid:
            cur = db.execute("DELETE FROM parts_manual_import_lock WHERE id=1 AND actor_id=?", (aid,))
            return cur.rowcount > 0
    return False


def refresh_dynamic_fields(part_id, expected, changes):
    """Atomic identity check and partial update; never overwrite concurrent technical edits."""
    init()
    with write_tx() as db:
        row=db.execute("SELECT * FROM parts_manual_items WHERE id=?",(part_id,)).fetchone()
        if not row or any(row[k]!=expected.get(k) for k in ("part_number","name","manufacturer")):
            return None
        updates={}
        if changes.get("photos"):
            from backend.ai.parts_ai_lookup import filter_product_photos
            updates["photos_json"]=json.dumps(filter_product_photos(_clean_photos(changes["photos"]),row["part_number"],row["name"],row["manufacturer"]))
        if changes.get("price_quotes"):
            quotes=_clean_price_quotes(changes["price_quotes"])
            if quotes:
                updates["price_quotes_json"]=json.dumps(quotes)
                if changes.get("estimated_price"):
                    updates["estimated_price"]=_clean_text(changes["estimated_price"],60)
        if updates:
            db.execute("UPDATE parts_manual_items SET "+",".join(k+"=?" for k in updates)+",updated_at=CURRENT_TIMESTAMP WHERE id=?",(*updates.values(),part_id))
    return get_part(part_id)


def delete_all_parts(expected_count):
    """Clear only Parts Manual catalog, guarded by exact count and active import lock."""
    init()
    with write_tx() as db:
        lock=db.execute("SELECT updated_at FROM parts_manual_import_lock WHERE id=1").fetchone()
        if lock and time.time()-float(lock["updated_at"] or 0)<=IMPORT_LOCK_TTL_SECS:
            raise ValueError("A bulk import is active. Stop it before deleting.")
        count=db.execute("SELECT COUNT(*) FROM parts_manual_items").fetchone()[0]
        if count!=expected_count:
            raise ValueError("Catalog changed. Reopen the menu and confirm again.")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_manual_photos'").fetchone():
            db.execute("DELETE FROM parts_manual_photos")
        db.execute("DELETE FROM parts_manual_items")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_visual_gallery'").fetchone():
            db.execute("DELETE FROM parts_visual_gallery")
        return count
