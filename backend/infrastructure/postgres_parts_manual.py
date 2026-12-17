"""Native Parts Manual catalog and import-lock operations for verified auxiliary schemas.

The caller must authorize all catalog mutations; a dedicated transaction lock
serializes catalog writes. No generated data or implicit schema creation.
"""
import json
import re
import time
import uuid
from contextlib import contextmanager
from psycopg import sql
from backend.infrastructure import parts_recovery
from backend.core.parts_manual_rules import (
    CATEGORIES, normalize_part_number, clean_payload, _row_to_dict, _score_part,
    _clean_text, _clean_photos, _clean_price_quotes
)
from backend.infrastructure.postgres_fleet_sheets import indexed_row

IMPORT_LOCK_TTL_SECS=90.0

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

class PostgresPartsManual:
    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_aux_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated auxiliary schemas are supported")
        self.pg=pg
        self.schema=schema

    @contextmanager
    def _connection(self,read_only):
        with self.pg.transaction(read_only=read_only) as conn:
            if read_only:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
            if not read_only:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":parts-catalog",))
            previous=conn.row_factory
            conn.row_factory=indexed_row
            try:
                yield conn
            finally:
                conn.row_factory=previous

    def read_conn(self):
        return self._connection(True)

    def write_tx(self):
        return self._connection(False)

    def get_verified_identity(self, part_number):
        with self.read_conn() as db:
            if not db.execute("SELECT to_regclass('parts_verified_identity') AS tab").fetchone()["tab"]:
                return None
            row = db.execute("SELECT name,category FROM parts_verified_identity WHERE part_number_norm=%s",
                             (normalize_part_number(part_number),)).fetchone()
            return (row["name"], row["category"]) if row else None

    def list_parts(self,q: str = "", category: str = "all") -> list[dict]:

        cat = (category or "all").strip().lower()
        with self.read_conn() as db:
            if cat and cat != "all" and cat in CATEGORIES:
                rows = db.execute(
                    "SELECT * FROM parts_manual_items WHERE category=%s ORDER BY created_at DESC, id DESC, name ASC",
                    (cat,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM parts_manual_items ORDER BY created_at DESC, id DESC, name ASC"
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

    def get_part(self,part_id: str) -> dict | None:

        with self.read_conn() as db:
            row = db.execute("SELECT * FROM parts_manual_items WHERE id=%s", (part_id,)).fetchone()
        return _row_to_dict(row) if row else None

    def find_existing_part(self,part_number: str) -> dict | None:
        """Return existing catalog entry matching part_number by primary part_number_norm or OEM cross-reference."""
        norm = normalize_part_number(part_number)
        if len(norm) < 3:
            return None

        with self.read_conn() as db:
            row = db.execute("SELECT * FROM parts_manual_items WHERE part_number_norm=%s LIMIT 1", (norm,)).fetchone()
            if row:
                return _row_to_dict(row)
            rows = db.execute("SELECT * FROM parts_manual_items").fetchall()
        for r in rows:
            item = _row_to_dict(r)
            for oem in item.get("oem_numbers") or []:
                if normalize_part_number(oem) == norm:
                    return item
        return None

    def create_part(self,body: dict, actor_id: str = "", actor_name: str = "", *, import_job=None) -> dict | None:

        data = clean_payload(body)
        pid = uuid.uuid4().hex[:16]
        with self.write_tx() as db:
            if import_job:
                job_id, lease, requested_pn = import_job
                job=db.execute("SELECT 1 FROM parts_import_jobs WHERE id=%s AND lease=%s AND lease_until>%s AND status='running' FOR UPDATE",(job_id,lease,time.time())).fetchone()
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
            self.insert_part(db,pid,data,actor_id,actor_name)
        return self.get_part(pid)

    @staticmethod
    def insert_part(db,pid,data,actor_id,actor_name):
        """Insert validated part inside the calling transaction (including job progress)."""
        db.execute(
            """INSERT INTO parts_manual_items (
                id, part_number, part_number_norm, name, manufacturer, category,
                equipment_type, related_context, estimated_price, price_quotes_json, location,
                oem_numbers_json, compatibility, summary, how_it_works,
                symptoms_json, checks_json, recommended_action,
                specs_json, photos_json, sources_json, keywords,
                created_by, created_by_name, created_at, updated_at
             ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS'),to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS'))""",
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

    def update_part(self,part_id: str, body: dict) -> dict | None:

        with self.write_tx() as db:
            existing_row=db.execute("SELECT * FROM parts_manual_items WHERE id=%s FOR UPDATE",(part_id,)).fetchone()
            if not existing_row:
                return None
            existing=_row_to_dict(existing_row)
            data=clean_payload({**existing, **(body or {})})
            db.execute(
                """UPDATE parts_manual_items SET
                    part_number=%s, part_number_norm=%s, name=%s, manufacturer=%s, category=%s,
                    equipment_type=%s, related_context=%s, estimated_price=%s, price_quotes_json=%s, location=%s,
                    oem_numbers_json=%s, compatibility=%s, summary=%s, how_it_works=%s,
                    symptoms_json=%s, checks_json=%s, recommended_action=%s,
                    specs_json=%s, photos_json=%s, sources_json=%s, keywords=%s,
                    updated_at=to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')
                   WHERE id=%s""",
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
        return self.get_part(part_id)

    def recovery_batches(self,limit=50,offset=0):
        with self.read_conn() as db:
            return db.execute("SELECT * FROM parts_recovery_batches WHERE restored_at IS NULL "
                              "ORDER BY created_at DESC,id LIMIT %s OFFSET %s",(limit,offset)).fetchall()

    @staticmethod
    def _require_idle(db):
        lock=db.execute("SELECT updated_at FROM parts_manual_import_lock WHERE id=1").fetchone()
        pending=db.execute("SELECT 1 FROM parts_import_jobs WHERE status IN ('queued','running') LIMIT 1").fetchone()
        if pending or (lock and time.time()-float(lock["updated_at"] or 0)<=IMPORT_LOCK_TTL_SECS):
            raise ValueError("A bulk import is active. Stop it before changing the catalog.")

    def restore_batch(self,batch,actor_id):
        with self.write_tx() as db:
            self._require_idle(db)
            return parts_recovery.restore(db,batch,actor_id)

    def delete_part(self,part_id: str,*,actor_id="") -> bool:

        with self.write_tx() as db:
            if not db.execute("SELECT 1 FROM parts_manual_items WHERE id=%s",(part_id,)).fetchone():
                return False
            parts_recovery.archive(db,"delete",actor_id,part_id=part_id)
            db.execute("DELETE FROM parts_manual_photos WHERE part_id=%s", (part_id,))
            cur = db.execute("DELETE FROM parts_manual_items WHERE id=%s", (part_id,))
            return cur.rowcount > 0

    def get_import_lock(self,ttl_secs: float = IMPORT_LOCK_TTL_SECS) -> dict | None:
        """Return active non-expired bulk import lock info (without token), or None."""

        now = time.time()
        with self.read_conn() as db:
            row = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
        if not row:
            return None
        if now - float(row["updated_at"] or 0) > ttl_secs:
            return None
        return _public_lock(row)

    def acquire_import_lock(
        self,
        actor_id: str,
        actor_name: str,
        source_name: str = "",
        total: int = 0,
        ttl_secs: float = IMPORT_LOCK_TTL_SECS,
    ) -> tuple[bool, str, dict]:
        """Atomically acquire the cross-user Parts Manual import lock. Returns (acquired, token, public_info)."""

        now = time.time()
        token = uuid.uuid4().hex
        with self.write_tx() as db:
            row = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
            if row and (now - float(row["updated_at"] or 0) <= ttl_secs):
                return False, "", _public_lock(row)
            db.execute(
                """INSERT INTO parts_manual_import_lock (
                    id, lock_token, actor_id, actor_name, source_name,
                    total, processed, imported, started_at, updated_at
                ) VALUES (1,%s,%s,%s,%s,%s,%s,%s,%s,%s)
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
        self,
        lock_token: str,
        processed: int | None = None,
        imported: int | None = None,
        ttl_secs: float = IMPORT_LOCK_TTL_SECS,
    ) -> tuple[bool, dict | None]:
        """Ensure no other user holds the active import lock; if caller holds it, refresh heartbeat & counters."""

        now = time.time()
        tok = str(lock_token or "").strip()
        with self.write_tx() as db:
            row = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
            if not row or (now - float(row["updated_at"] or 0) > ttl_secs):
                return True, None
            if not tok or row["lock_token"] != tok:
                return False, _public_lock(row)
            new_proc = int(processed) if processed is not None else int(row["processed"] or 0)
            new_imp = int(imported) if imported is not None else int(row["imported"] or 0)
            db.execute(
                "UPDATE parts_manual_import_lock SET processed=%s, imported=%s, updated_at=%s WHERE id=1 AND lock_token=%s",
                (max(0, new_proc), max(0, new_imp), now, tok),
            )
            updated = db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
        return True, _public_lock(updated)

    def release_import_lock(self,lock_token: str = "", actor_id: str = "") -> bool:
        """Release the active import lock if lock_token matches (or actor_id matches when token omitted)."""

        tok = str(lock_token or "").strip()
        aid = str(actor_id or "").strip()
        with self.write_tx() as db:
            if tok:
                cur = db.execute("DELETE FROM parts_manual_import_lock WHERE id=1 AND lock_token=%s", (tok,))
                return cur.rowcount > 0
            if aid:
                cur = db.execute("DELETE FROM parts_manual_import_lock WHERE id=1 AND actor_id=%s", (aid,))
                return cur.rowcount > 0
        return False

    def refresh_dynamic_fields(self,part_id, expected, changes):
        """Atomic identity check and partial update; never overwrite concurrent technical edits."""

        with self.write_tx() as db:
            row=db.execute("SELECT * FROM parts_manual_items WHERE id=%s",(part_id,)).fetchone()
            if not row or any(row[k]!=expected.get(k) for k in ("part_number","name","manufacturer")):
                return None
            current=_row_to_dict(row)
            if changes.get("price_quotes") and any(current[k]!=expected.get(k) for k in ("estimated_price","price_quotes")):
                return None
            if changes.get("photos") and current["photos"]!=expected.get("photos"):
                return None
            updates={}
            if changes.get("photos"):
                from backend.ai.parts_ai_lookup import filter_product_photos
                verified=filter_product_photos(_clean_photos(changes["photos"]),row["part_number"],row["name"],row["manufacturer"])
                if verified:
                    updates["photos_json"]=json.dumps(verified)
            if changes.get("price_quotes"):
                quotes=_clean_price_quotes(changes["price_quotes"])
                if quotes:
                    updates["price_quotes_json"]=json.dumps(quotes)
                    if changes.get("estimated_price"):
                        updates["estimated_price"]=_clean_text(changes["estimated_price"],60)
            if updates:
                db.execute("UPDATE parts_manual_items SET "+",".join(k+"=%s" for k in updates)+",updated_at=to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS') WHERE id=%s",(*updates.values(),part_id))
        return self.get_part(part_id)

    def delete_all_parts(self,expected_count,*,actor_id=""):
        """Clear only Parts Manual catalog, guarded by exact count and active import lock."""

        with self.write_tx() as db:
            self._require_idle(db)
            count=db.execute("SELECT COUNT(*) FROM parts_manual_items").fetchone()[0]
            if count!=expected_count:
                raise ValueError("Catalog changed. Reopen the menu and confirm again.")
            parts_recovery.archive(db,"clear",actor_id)
            db.execute("DELETE FROM parts_manual_photos")
            db.execute("DELETE FROM parts_manual_items")
            db.execute("DELETE FROM parts_visual_gallery")
            return count
