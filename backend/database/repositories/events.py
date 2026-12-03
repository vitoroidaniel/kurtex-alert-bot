"""Native event cursor reads, bounded delta batches and version lookups."""
from __future__ import annotations
import json
from pathlib import Path
from backend.database.transactions import repository_cursor

def get_latest_event_cursor(data_dir: Path | str | None = None, *, db) -> int:
    with repository_cursor(db, data_dir) as conn:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM case_events").fetchone()
        return int(row["max_id"]) if row else 0


def get_events_since(cursor: int, limit: int = 120, data_dir: Path | str | None = None, *, db) -> list[dict]:
    with repository_cursor(db, data_dir) as conn:
        rows = conn.execute(
            """SELECT id, case_id, event_type, actor_id, actor_name, summary_json, created_at
               FROM case_events
               WHERE id > %s
               ORDER BY id ASC
               LIMIT %s""",
            (max(0, int(cursor)), max(1, min(int(limit), 500))),
        ).fetchall()
    result = []
    for r in rows:
        try:
            summary = json.loads(r["summary_json"])
        except Exception:
            summary = {}
        result.append({
            "cursor": int(r["id"]),
            "case_id": r["case_id"],
            "event_type": r["event_type"],
            "actor_id": r["actor_id"],
            "actor_name": r["actor_name"],
            "summary": summary,
            "created_at": r["created_at"],
        })
    return result


def get_version(key, data_dir=None, *, db):
    with repository_cursor(db, data_dir) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=%s", (key,)).fetchone()
        return int(row["value"]) if row else 0
