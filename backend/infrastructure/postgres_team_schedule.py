"""Team Schedule against the migrated core schema."""
import re
import secrets
from datetime import date, datetime, timezone
from contextlib import contextmanager
from psycopg import sql

VALID_SHIFT_KINDS = frozenset(
    {"morning", "day", "night", "holiday", "day_off", "sick", "meeting", "custom"}
)
VALID_COLORS = (
    "amber",
    "purple",
    "emerald",
    "sky",
    "taupe",
    "brown",
    "indigo",
    "crimson",
    "coral",
    "teal",
)
KIND_DEFAULT_SUFFIX = {
    "morning": "Morning",
    "day": "Day",
    "night": "Night",
    "holiday": "Holiday",
    "day_off": "Day Off",
    "sick": "Sick Leave",
    "meeting": "Meeting",
    "custom": "",
}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
MAX_BLOCK_SPAN_DAYS = 90

def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_ymd(value: object) -> date | None:
    raw = str(value or "").strip()
    if not DATE_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _validate_time(value: object, label: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not TIME_RE.match(raw):
        raise ValueError(f"Invalid {label} (expected HH:MM).")
    return raw


def _pick_color(seed: str) -> str:
    h = 0
    for idx, ch in enumerate(str(seed or "kurtex")):
        h = (h * 31 + ord(ch) * (idx + 1)) % len(VALID_COLORS)
    return VALID_COLORS[h]


def _slug_member_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return "member:" + (slug or secrets.token_hex(4))


def _upsert_member_color(conn, user_id: str, user_name: str, preferred: str = "") -> str:
    pref = str(preferred or "").strip().lower()
    if pref in VALID_COLORS:
        conn.execute(
            "INSERT INTO ts_member_colors(user_id, user_name, color) VALUES(%s, %s, %s) "
            "ON CONFLICT(user_id) DO UPDATE SET user_name=excluded.user_name, color=excluded.color",
            (user_id, user_name, pref),
        )
        return pref
    row = conn.execute("SELECT color FROM ts_member_colors WHERE user_id=%s", (user_id,)).fetchone()
    if row and row["color"] in VALID_COLORS:
        return str(row["color"])
    col = _pick_color(user_id or user_name)
    conn.execute(
        "INSERT INTO ts_member_colors(user_id, user_name, color) VALUES(%s, %s, %s) ON CONFLICT(user_id) DO NOTHING",
        (user_id, user_name, col),
    )
    return col


class TeamSchedule:
    parse_ymd = staticmethod(parse_ymd)

    def __init__(self, config):
        self.config = config

    @contextmanager
    def _db(self,write=False):
        with self.config.pg.transaction(read_only=not write) as conn:
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.config.core)))
            if write:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.config.core+":schedule",))
            yield conn

    def resolve_member_colors_batch(self,members):
        saved=self.get_member_colors()
        return {uid:saved.get(uid) or _pick_color(uid or name) for uid,name in members}

    def get_member_colors(self) -> dict[str, str]:
        with self._db() as conn:
            rows = conn.execute("SELECT user_id, color FROM ts_member_colors").fetchall()
            return {str(r["user_id"]): str(r["color"]) for r in rows if r["color"] in VALID_COLORS}


    def list_blocks(self, range_start: str, range_end: str) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM ts_blocks WHERE end_date>=%s AND start_date<=%s "
                "ORDER BY start_date ASC, user_name ASC, id ASC",
                (range_start, range_end),
            ).fetchall()
            return [dict(r) for r in rows]


    def create_block(self, payload: dict, actor_name: str = "") -> dict:
        if not isinstance(payload, dict):
            raise ValueError("Invalid schedule block payload.")
        member_name = str(payload.get("user_name") or "").strip()[:80]
        if not member_name:
            raise ValueError("Team member name is required.")
        member_id = str(payload.get("user_id") or "").strip()[:80] or _slug_member_id(member_name)
        shift_kind = str(payload.get("shift_kind") or "day").strip().lower()
        if shift_kind not in VALID_SHIFT_KINDS:
            raise ValueError("Invalid shift or event type.")
        d1 = parse_ymd(payload.get("start_date"))
        d2 = parse_ymd(payload.get("end_date") if payload.get("end_date") is not None else payload.get("start_date"))
        if not d1 or not d2:
            raise ValueError("Provide valid start and end dates (YYYY-MM-DD).")
        if d2 < d1:
            raise ValueError("End date must be on or after start date.")
        if (d2 - d1).days + 1 > MAX_BLOCK_SPAN_DAYS:
            raise ValueError(f"Schedule block cannot exceed {MAX_BLOCK_SPAN_DAYS} consecutive days.")
        start_time = _validate_time(payload.get("start_time"), "start time")
        end_time = _validate_time(payload.get("end_time"), "end time")
        title = str(payload.get("title") or "").strip()[:90]
        if not title:
            suffix = KIND_DEFAULT_SUFFIX.get(shift_kind, "")
            title = f"{member_name} {suffix}".strip()
        note = str(payload.get("note") or "").strip()[:400]
        preferred_color = str(payload.get("color") or "").strip().lower()
        if preferred_color and preferred_color not in VALID_COLORS:
            raise ValueError("Invalid color choice.")

        block_id = "ts_" + secrets.token_hex(8)
        iso = _utc_iso_now()
        with self._db(True) as conn:
            color = _upsert_member_color(conn, member_id, member_name, preferred_color)
            conn.execute(
                "INSERT INTO ts_blocks(id, user_id, user_name, title, shift_kind, start_date, end_date, "
                "start_time, end_time, color, note, created_by, created_at, updated_at) "
                "VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    block_id,
                    member_id,
                    member_name,
                    title,
                    shift_kind,
                    d1.isoformat(),
                    d2.isoformat(),
                    start_time,
                    end_time,
                    color,
                    note,
                    str(actor_name or "")[:80],
                    iso,
                    iso,
                ),
            )
            row = conn.execute("SELECT * FROM ts_blocks WHERE id=%s", (block_id,)).fetchone()
            return dict(row)


    def update_block(self, block_id: str, payload: dict) -> dict | None:
        if not isinstance(payload, dict):
            raise ValueError("Invalid schedule block payload.")
        with self._db(True) as conn:
            existing = conn.execute("SELECT * FROM ts_blocks WHERE id=%s", (block_id,)).fetchone()
            if not existing:
                return None
            member_name = (
                str(payload.get("user_name")).strip()[:80]
                if "user_name" in payload and payload.get("user_name") is not None
                else str(existing["user_name"])
            )
            if not member_name:
                raise ValueError("Team member name is required.")
            if "user_id" in payload and payload.get("user_id") is not None and str(payload.get("user_id")).strip():
                member_id = str(payload.get("user_id")).strip()[:80]
            elif member_name != existing["user_name"]:
                member_id = _slug_member_id(member_name)
            else:
                member_id = str(existing["user_id"])

            shift_kind = (
                str(payload.get("shift_kind") or "").strip().lower()
                if "shift_kind" in payload
                else str(existing["shift_kind"])
            )
            if shift_kind not in VALID_SHIFT_KINDS:
                raise ValueError("Invalid shift or event type.")

            d1 = parse_ymd(payload.get("start_date") if "start_date" in payload else existing["start_date"])
            d2 = parse_ymd(payload.get("end_date") if "end_date" in payload else existing["end_date"])
            if not d1 or not d2:
                raise ValueError("Provide valid start and end dates (YYYY-MM-DD).")
            if d2 < d1:
                raise ValueError("End date must be on or after start date.")
            if (d2 - d1).days + 1 > MAX_BLOCK_SPAN_DAYS:
                raise ValueError(f"Schedule block cannot exceed {MAX_BLOCK_SPAN_DAYS} consecutive days.")

            start_time = _validate_time(
                payload.get("start_time") if "start_time" in payload else existing["start_time"],
                "start time",
            )
            end_time = _validate_time(
                payload.get("end_time") if "end_time" in payload else existing["end_time"],
                "end time",
            )
            title = (
                str(payload.get("title") or "").strip()[:90]
                if "title" in payload
                else str(existing["title"])
            )
            if not title:
                suffix = KIND_DEFAULT_SUFFIX.get(shift_kind, "")
                title = f"{member_name} {suffix}".strip()
            note = (
                str(payload.get("note") or "").strip()[:400]
                if "note" in payload
                else str(existing["note"])
            )
            preferred_color = (
                str(payload.get("color") or "").strip().lower()
                if "color" in payload
                else str(existing["color"])
            )
            if preferred_color and preferred_color not in VALID_COLORS:
                raise ValueError("Invalid color choice.")
            color = _upsert_member_color(conn, member_id, member_name, preferred_color or str(existing["color"]))

            conn.execute(
                "UPDATE ts_blocks SET user_id=%s, user_name=%s, title=%s, shift_kind=%s, start_date=%s, end_date=%s, "
                "start_time=%s, end_time=%s, color=%s, note=%s, updated_at=%s WHERE id=%s",
                (
                    member_id,
                    member_name,
                    title,
                    shift_kind,
                    d1.isoformat(),
                    d2.isoformat(),
                    start_time,
                    end_time,
                    color,
                    note,
                    _utc_iso_now(),
                    block_id,
                ),
            )
            row = conn.execute("SELECT * FROM ts_blocks WHERE id=%s", (block_id,)).fetchone()
            return dict(row)


    def delete_block(self, block_id: str) -> bool:
        with self._db(True) as conn:
            cur = conn.execute("DELETE FROM ts_blocks WHERE id=%s", (block_id,))
            return cur.rowcount > 0
