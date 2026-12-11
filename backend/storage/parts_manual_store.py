"""SQLite-backed Parts Manual catalog with high-accuracy fuzzy & OEM cross-reference search."""
from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
import csv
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
            # Preserve original rows before correcting confirmed identities.
            from backend.ai.parts_ai_lookup import component_identity_agrees
            db.execute("""CREATE TABLE IF NOT EXISTS parts_verified_identity (
                part_number_norm TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                confirmed_by TEXT NOT NULL, confirmed_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            db.execute("""CREATE TABLE IF NOT EXISTS parts_identity_archive (
                id INTEGER PRIMARY KEY, part_id TEXT NOT NULL, original_json TEXT NOT NULL,
                reason TEXT NOT NULL, archived_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            # Historical corrections are imported once, never consulted by search.
            db.execute("CREATE TABLE IF NOT EXISTS parts_identity_migrations (name TEXT PRIMARY KEY, applied_at TEXT DEFAULT CURRENT_TIMESTAMP)")
            migration = "verified-identities-20261211"
            if not db.execute("SELECT 1 FROM parts_identity_migrations WHERE name=?", (migration,)).fetchone():
                seed_file = Path(__file__).with_name("migrations") / "verified-identities-20261211.csv"
                with seed_file.open(encoding="utf-8", newline="") as seed:
                    for item in csv.DictReader(seed):
                        db.execute("INSERT OR IGNORE INTO parts_verified_identity(part_number_norm,name,category,confirmed_by) VALUES(?,?,?,?)",
                                   (normalize_part_number(item["part_number"]),item["name"],item["category"],"agent-confirmed-hotfix"))
                db.execute("INSERT INTO parts_identity_migrations(name) VALUES(?)",(migration,))
            # Initialization must never rewrite existing catalog records.
        _INIT_PATHS.add(path)


def normalize_part_number(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def get_verified_identity(part_number):
    init()
    with read_conn() as db:
        row = db.execute("SELECT name,category FROM parts_verified_identity WHERE part_number_norm=?",
                         (normalize_part_number(part_number),)).fetchone()
    return (row["name"],row["category"]) if row else None


def confirm_current_identity(part_id, actor_id, expected_name):
    init()
    with write_tx() as db:
        row = db.execute("SELECT * FROM parts_manual_items WHERE id=?",(part_id,)).fetchone()
        if not row or row["name"] != expected_name:
            return False
        norm = row["part_number_norm"]
        if len(norm) < 4 or normalize_part_number(row["name"]) == norm:
            raise ValueError("A meaningful part number and component name are required")
        db.execute("""INSERT INTO parts_verified_identity(part_number_norm,name,category,confirmed_by)
                      VALUES(?,?,?,?) ON CONFLICT(part_number_norm) DO UPDATE SET name=excluded.name,
                      category=excluded.category,confirmed_by=excluded.confirmed_by,confirmed_at=CURRENT_TIMESTAMP""",
                   (norm,row["name"],row["category"],str(actor_id)))
    return True


def _clean_text(value, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _clean_multiline(value, limit: int = 2000) -> str:
    return str(value or "").strip()[:limit]


def _clean_str_list(raw, max_items: int = 15, max_len: int = 260) -> list[str]:
    if isinstance(raw, str):
        raw = [x.strip() for x in re.split(r"[\r\n,]+", raw) if x.strip()]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        txt = _clean_text(item, max_len)
        if not txt:
            continue
        key = txt.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(txt)
        if len(out) >= max_items:
            break
    return out


def _clean_specs(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = _clean_text(item.get("label") or item.get("name"), 80)
        value = _clean_text(item.get("value"), 180)
        if not label or not value:
            continue
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"label": label, "value": value})
        if len(out) >= 20:
            break
    return out


def _safe_http_url(url: str) -> str:
    u = str(url or "").strip()
    if len(u) > 1200 or any(ch in u for ch in ("\r", "\n", "\x00", " ")):
        return ""
    if not u.startswith(("http://", "https://")):
        return ""
    return u


def _clean_photos(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            img = _safe_http_url(item)
            if not img or img in seen:
                continue
            seen.add(img)
            out.append({"image_url": img, "thumbnail_url": img, "source_url": img, "title": "", "source": ""})
        elif isinstance(item, dict):
            img = _safe_http_url(item.get("image_url") or item.get("url") or "")
            if not img or img in seen:
                continue
            seen.add(img)
            thumb = _safe_http_url(item.get("thumbnail_url") or "") or img
            src_url = _safe_http_url(item.get("source_url") or "") or img
            out.append({
                "image_url": img,
                "thumbnail_url": thumb,
                "source_url": src_url,
                "title": _clean_text(item.get("title"), 160),
                "source": _clean_text(item.get("source"), 80),
            })
        if len(out) >= 10:
            break
    return out


def _clean_sources(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            url = _safe_http_url(item)
            if not url or url in seen:
                continue
            seen.add(url)
            out.append({"title": url[:160], "url": url, "source": "", "origin": "user"})
        elif isinstance(item, dict):
            url = _safe_http_url(item.get("url") or item.get("link") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            entry = {
                "title": _clean_text(item.get("title") or url, 160),
                "url": url,
                "source": _clean_text(item.get("source"), 80),
            }
            if item.get("origin") in ("user", "web"):
                entry["origin"] = item["origin"]
            out.append(entry)
        if len(out) >= 10:
            break
    return out


def _clean_price_quotes(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, float]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        shop = _clean_text(item.get("shop") or item.get("source"), 80)
        price_txt = _clean_text(item.get("price"), 30)
        price_num_raw = item.get("price_num")
        try:
            price_num = round(float(price_num_raw), 2) if price_num_raw is not None else 0.0
        except Exception:
            price_num = 0.0
        if price_num <= 0.0 and price_txt:
            m = re.search(r"(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d{1,5}(?:\.\d{1,2})?)", price_txt)
            if m:
                try:
                    price_num = round(float(m.group(1).replace(",", "")), 2)
                except Exception:
                    price_num = 0.0
        if not shop or not price_txt or not (1.0 <= price_num <= 25000.0):
            continue
        url = _safe_http_url(item.get("url") or "")
        source = _clean_text(item.get("source"), 80)
        origin = item.get("origin") if item.get("origin") in ("user", "distributor", "web") else "distributor"
        key = (shop.lower(), price_num)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "shop": shop,
            "price": price_txt,
            "price_num": price_num,
            "url": url,
            "source": source,
            "origin": origin,
        })
        if len(out) >= 10:
            break
    out.sort(key=lambda q: q["price_num"])
    return out


def clean_payload(body: dict) -> dict:
    if not isinstance(body, dict):
        raise ValueError("Invalid part payload")
    name = _clean_text(body.get("name"), 160)
    part_number = _clean_text(body.get("part_number"), 80)
    if not name and part_number:
        name = part_number
    if not name:
        raise ValueError("Part name or part number is required")
    cat = _clean_text(body.get("category"), 30).lower()
    if cat not in CATEGORIES:
        cat = "other"
    eq_type = _clean_text(body.get("equipment_type"), 20).lower()
    if eq_type not in EQUIPMENT_TYPES:
        eq_type = ""
    from backend.ai.parts_ai_lookup import filter_product_photos, confirmed_identity
    known = confirmed_identity(part_number, name)
    if known:
        name, cat = known
    return {
        "part_number": part_number,
        "part_number_norm": normalize_part_number(part_number),
        "name": name,
        "manufacturer": _clean_text(body.get("manufacturer"), 80),
        "category": cat,
        "equipment_type": eq_type,
        "related_context": _clean_multiline(body.get("related_context"), 500),
        "estimated_price": _clean_text(body.get("estimated_price"), 60),
        "price_quotes": _clean_price_quotes(body.get("price_quotes")),
        "location": _clean_text(body.get("location"), 140),
        "oem_numbers": _clean_str_list(body.get("oem_numbers"), max_items=30, max_len=64),
        "compatibility": _clean_text(body.get("compatibility"), 400),
        "summary": _clean_multiline(body.get("summary"), 2400),
        "how_it_works": _clean_multiline(body.get("how_it_works"), 3000),
        "symptoms": _clean_str_list(body.get("symptoms"), max_items=15, max_len=240),
        "checks": _clean_str_list(body.get("checks"), max_items=15, max_len=260),
        "recommended_action": _clean_multiline(body.get("recommended_action"), 2000),
        "specs": _clean_specs(body.get("specs")),
        "photos": filter_product_photos(_clean_photos(body.get("photos")), part_number, name, _clean_text(body.get("manufacturer"), 80)),
        "sources": _clean_sources(body.get("sources")),
        "keywords": _clean_text(body.get("keywords"), 500),
    }


def _row_to_dict(row) -> dict:
    def _jload(raw, fallback):
        try:
            v = json.loads(raw or "")
            return v if isinstance(v, type(fallback)) else fallback
        except Exception:
            return fallback

    from backend.ai.parts_ai_lookup import filter_product_photos
    return {
        "id": row["id"],
        "part_number": row["part_number"],
        "name": row["name"],
        "manufacturer": row["manufacturer"],
        "category": row["category"],
        "equipment_type": row["equipment_type"] if "equipment_type" in row.keys() else "",
        "related_context": row["related_context"] if "related_context" in row.keys() else "",
        "estimated_price": row["estimated_price"] if "estimated_price" in row.keys() else "",
        "price_quotes": _jload(row["price_quotes_json"], []) if "price_quotes_json" in row.keys() else [],
        "location": row["location"],
        "oem_numbers": _jload(row["oem_numbers_json"], []),
        "compatibility": row["compatibility"],
        "summary": row["summary"],
        "how_it_works": row["how_it_works"],
        "symptoms": _jload(row["symptoms_json"], []),
        "checks": _jload(row["checks_json"], []),
        "recommended_action": row["recommended_action"],
        "specs": _jload(row["specs_json"], []),
        "photos": filter_product_photos(_jload(row["photos_json"], []), row["part_number"], row["name"], row["manufacturer"]),
        "sources": _jload(row["sources_json"], []),
        "keywords": row["keywords"],
        "created_by": row["created_by"],
        "created_by_name": row["created_by_name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _score_part(part: dict, query: str) -> float:
    q = query.strip().lower()
    if not q:
        return 1.0
    q_norm = normalize_part_number(q)
    score = 0.0

    pn_norm = normalize_part_number(part.get("part_number", ""))
    oem_norms = [normalize_part_number(x) for x in (part.get("oem_numbers") or []) if x]

    if q_norm and pn_norm:
        if q_norm == pn_norm:
            score += 140.0
        elif pn_norm.startswith(q_norm) or pn_norm.endswith(q_norm):
            score += 95.0
        elif len(q_norm) >= 3 and q_norm in pn_norm:
            score += 75.0
        elif len(pn_norm) >= 4 and pn_norm in q_norm:
            score += 70.0

    if q_norm and oem_norms:
        if any(q_norm == o for o in oem_norms):
            score += 125.0
        elif any(len(q_norm) >= 3 and (q_norm in o or o in q_norm) for o in oem_norms):
            score += 80.0

    name_l = (part.get("name") or "").lower()
    mfg_l = (part.get("manufacturer") or "").lower()
    loc_l = (part.get("location") or "").lower()
    eq_l = (part.get("equipment_type") or "").lower()
    rel_l = (part.get("related_context") or "").lower()
    compat_l = (part.get("compatibility") or "").lower()
    kw_l = (part.get("keywords") or "").lower()
    summary_l = (part.get("summary") or "").lower()
    symptoms_l = " ".join(part.get("symptoms") or []).lower()
    specs_l = " ".join(f"{s.get('label','')} {s.get('value','')}" for s in (part.get("specs") or [])).lower()

    if q in name_l:
        score += 70.0
    if q in mfg_l:
        score += 45.0
    if q in compat_l or q in kw_l or q in rel_l:
        score += 35.0
    if q in symptoms_l or q in summary_l or q in loc_l or q in specs_l or q in eq_l:
        score += 25.0

    hay = " ".join([
        part.get("part_number", ""),
        " ".join(part.get("oem_numbers") or []),
        name_l, mfg_l, loc_l, eq_l, rel_l, compat_l, kw_l, summary_l, symptoms_l, specs_l,
    ]).lower()
    hay_tokens = set(re.findall(r"[a-z0-9]{2,}", hay))
    q_tokens = [t for t in re.findall(r"[a-z0-9]{2,}", q) if t not in {"the", "for", "and", "part", "truck"}]

    if q_tokens:
        matched = 0
        for tok in q_tokens:
            if tok in hay:
                matched += 1
                score += 18.0
            elif len(tok) >= 4:
                # Typo tolerance (e.g. "altrenator" -> "alternator", "thermostatt" -> "thermostat")
                best_ratio = max((SequenceMatcher(None, tok, ht).ratio() for ht in hay_tokens if abs(len(ht) - len(tok)) <= 2), default=0.0)
                if best_ratio >= 0.78:
                    matched += 1
                    score += 12.0 * best_ratio
        if matched == len(q_tokens):
            score += 30.0
        elif matched == 0 and score == 0.0:
            return 0.0

    return score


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
    with read_conn() as db:
        original = db.execute("SELECT * FROM parts_manual_items WHERE id=?", (part_id,)).fetchone()
    if not original:
        return None
    existing = _row_to_dict(original)
    # An incomplete enrichment draft is not an instruction to erase saved fields.
    body = dict(body or {})
    allow_clear = body.pop("allow_clear_fields", False) is True
    if not allow_clear:
        body = {k:v for k,v in body.items() if v not in (None, "", [], {})}
        if body.get("name") == existing.get("part_number") and existing.get("name") != existing.get("part_number"):
            body.pop("name", None)
        if body.get("category") == "other" and existing.get("category") != "other":
            body.pop("category", None)
        if str(body.get("summary") or "").startswith(("Exact product identity not yet verified", "No reliable exact-part evidence", "Product identity supported by supplier evidence. Technical details require", "Identity confirmed by an agent")):
            body.pop("summary", None)
    merged = {**existing, **body}
    data = clean_payload(merged)
    if not allow_clear and not data["photos"]:
        # Preserve even legacy photos hidden by the display-time filter.
        data["photos"] = json.loads(original["photos_json"] or "[]")
    with write_tx() as db:
        current = db.execute("SELECT * FROM parts_manual_items WHERE id=?", (part_id,)).fetchone()
        if not current:
            return None
        # Compare the full row snapshot, not second-resolution updated_at alone.
        if dict(current) != dict(original):
            raise ValueError("Part changed during editing. Reload before saving.")
        db.execute("INSERT INTO parts_identity_archive(part_id,original_json,reason) VALUES(?,?,?)",
                   (part_id,json.dumps(dict(current)),"manual edit before update"))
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


def _archive_deleted_photos(db, part_id=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_manual_photos'").fetchone():
        return
    db.execute("CREATE TABLE IF NOT EXISTS parts_deleted_photo_archive AS SELECT *, CURRENT_TIMESTAMP AS archived_at FROM parts_manual_photos WHERE 0")
    if part_id is None:
        db.execute("INSERT INTO parts_deleted_photo_archive SELECT *,CURRENT_TIMESTAMP FROM parts_manual_photos")
    else:
        db.execute("INSERT INTO parts_deleted_photo_archive SELECT *,CURRENT_TIMESTAMP FROM parts_manual_photos WHERE part_id=?",(part_id,))


def delete_part(part_id: str) -> bool:
    init()
    with write_tx() as db:
        row=db.execute("SELECT * FROM parts_manual_items WHERE id=?", (part_id,)).fetchone()
        if row:
            db.execute("INSERT INTO parts_identity_archive(part_id,original_json,reason) VALUES(?,?,?)",
                       (part_id,json.dumps(dict(row)),"single part deletion backup"))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_manual_photos'").fetchone():
            _archive_deleted_photos(db,part_id)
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
            incoming=filter_product_photos(_clean_photos(changes["photos"]),row["part_number"],row["name"],row["manufacturer"])
            if incoming:
                updates["photos_json"]=json.dumps(incoming)
        if changes.get("price_quotes"):
            quotes=_clean_price_quotes(changes["price_quotes"])
            if quotes:
                updates["price_quotes_json"]=json.dumps(quotes)
                if changes.get("estimated_price"):
                    updates["estimated_price"]=_clean_text(changes["estimated_price"],60)
        if updates:
            db.execute("INSERT INTO parts_identity_archive(part_id,original_json,reason) VALUES(?,?,?)",
                       (part_id,json.dumps(dict(row)),"dynamic refresh before update"))
            db.execute("UPDATE parts_manual_items SET "+",".join(k+"=?" for k in updates)+",updated_at=CURRENT_TIMESTAMP WHERE id=?",(*updates.values(),part_id))
    return get_part(part_id)


def reidentify_part(part_id, expected, draft):
    """Replace technical identity only after exact evidence; archive the previous row."""
    init()
    technical = ("name","manufacturer","category","location","compatibility","summary",
                 "how_it_works","recommended_action","keywords")
    lists = ("oem_numbers","symptoms","checks","specs","sources")
    # Clean outside the write transaction to avoid nested storage operations.
    data = clean_payload({**draft,"part_number":expected["part_number"],"equipment_type":expected["equipment_type"],
                          "related_context":expected["related_context"]})
    with write_tx() as db:
        row = db.execute("SELECT * FROM parts_manual_items WHERE id=?",(part_id,)).fetchone()
        if not row or any(row[k] != expected.get(k) for k in ("part_number","name","manufacturer","updated_at")):
            return None
        for key in technical:
            if row[key] != expected.get(key):
                return None
        for key in lists:
            if json.loads(row[key+"_json"] or "[]") != expected.get(key):
                return None
        db.execute("INSERT INTO parts_identity_archive(part_id,original_json,reason) VALUES(?,?,?)",
                   (part_id,json.dumps(dict(row)),"explicit re-identification"))
        updates = {k:data[k] for k in technical if data[k]}
        if data["category"] == "other" and row["category"] != "other":
            updates.pop("category",None)
        if data["name"] == row["part_number"] and row["name"] != row["part_number"]:
            updates.pop("name",None)
        if row["summary"] and str(data["summary"]).startswith(("Exact product identity not yet verified", "No reliable exact-part evidence", "Product identity supported by supplier evidence. Technical details require", "Identity confirmed by an agent")):
            updates.pop("summary",None)
        updates.update({k+"_json":json.dumps(data[k]) for k in lists if data[k]})
        from backend.ai.parts_ai_lookup import component_families
        old_family = component_families(row["name"])
        new_family = component_families(data["name"])
        if (old_family and new_family and old_family.isdisjoint(new_family)) or (row["manufacturer"] and data["manufacturer"] and row["manufacturer"].casefold() != data["manufacturer"].casefold()):
            # Conflicting identity needs a deliberate manual correction, never a destructive AI refresh.
            return None
        if not updates:
            return None
        db.execute("UPDATE parts_manual_items SET "+",".join(k+"=?" for k in updates)+",updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (*updates.values(),part_id))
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
        # Preserve raw catalog rows before the explicitly confirmed destructive operation.
        db.executemany("INSERT INTO parts_identity_archive(part_id,original_json,reason) VALUES(?,?,?)",
                       [(r["id"],json.dumps(dict(r)),"catalog deletion backup") for r in db.execute("SELECT * FROM parts_manual_items")])
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_manual_photos'").fetchone():
            _archive_deleted_photos(db)
            db.execute("DELETE FROM parts_manual_photos")
        db.execute("DELETE FROM parts_manual_items")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_visual_gallery'").fetchone():
            db.execute("CREATE TABLE IF NOT EXISTS parts_deleted_gallery_archive AS SELECT *,CURRENT_TIMESTAMP AS archived_at FROM parts_visual_gallery WHERE 0")
            db.execute("INSERT INTO parts_deleted_gallery_archive SELECT *,CURRENT_TIMESTAMP FROM parts_visual_gallery")
            db.execute("DELETE FROM parts_visual_gallery")
        return count
