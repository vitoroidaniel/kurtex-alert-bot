"""What's new posts that wait: drafts, and posts that go out by themselves at a set time."""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from backend.storage import db, my_reports

logger = logging.getLogger(__name__)
FIELDS = "id,version,title,body,fixed_json,publish_at,created_by,created_at"


def _row(row) -> dict:
    item = dict(row)
    item["fixed"] = json.loads(item.pop("fixed_json") or "[]")
    return item


def moment(value) -> str:
    """'' for a draft, or the time in UTC. Raises ValueError with words for the person."""
    if value in (None, ""):
        return ""
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Choose a day and a time.") from None
    if when.tzinfo is None:
        raise ValueError("Choose a day and a time.")
    now = datetime.now(timezone.utc)
    if when <= now:
        raise ValueError("Choose a time in the future.")
    if when > now + timedelta(days=366):
        raise ValueError("Choose a time within a year.")
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def list_plans(data_dir) -> list[dict]:
    with db.read_conn(data_dir) as conn:
        # Next one first, drafts at the end.
        return [_row(r) for r in conn.execute(f"SELECT {FIELDS} FROM dashboard_release_plans ORDER BY publish_at='',publish_at,id")]


def save(data_dir, note: dict, publish_at: str, author: str, plan_id: int | None = None) -> int | None:
    """Keeps a new post, or changes a waiting one. None when it is gone, for example because it was just published."""
    values = (note["version"], note["title"], note["body"], json.dumps(note["fixed"]), publish_at)
    with db.write_tx(data_dir) as conn:
        if plan_id is None:
            return conn.execute("INSERT INTO dashboard_release_plans(version,title,body,fixed_json,publish_at,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                                values + (author, datetime.now(timezone.utc).isoformat())).lastrowid
        done = conn.execute("UPDATE dashboard_release_plans SET version=?,title=?,body=?,fixed_json=?,publish_at=? WHERE id=?", values + (plan_id,))
        return plan_id if done.rowcount else None


def move(data_dir, plan_id: int, publish_at: str) -> bool:
    with db.write_tx(data_dir) as conn:
        return bool(conn.execute("UPDATE dashboard_release_plans SET publish_at=? WHERE id=?", (publish_at, plan_id)).rowcount)


def remove(data_dir, plan_id: int) -> bool:
    with db.write_tx(data_dir) as conn:
        return bool(conn.execute("DELETE FROM dashboard_release_plans WHERE id=?", (plan_id,)).rowcount)


def _insert(conn, note: dict, author: str):
    release_id = conn.execute("INSERT INTO dashboard_release_notes(version,title,body,created_by,created_at) VALUES(?,?,?,?,?)",
                              (note["version"], note["title"], note["body"], author, datetime.now(timezone.utc).isoformat())).lastrowid
    return release_id, my_reports.link_fixed(conn, release_id, note["fixed"])


def notice(title: str, body: str) -> dict:
    """What the bell says about a post."""
    return {"title": "Kurtex update: " + title[:75], "message": body[:160]}


def _tell(release_id: int, note: dict, fixed_people: dict) -> None:
    from backend.storage import feedback_store
    from backend.storage.user_store import get_all_user_dicts
    try:
        told = set()
        for fid, people in fixed_people.items():
            feedback_store.notify_feedback_users(people[:1], title="Your report was fixed", message="In the update: " + note["title"], feedback_id=fid, kind="issue_fixed")
            told.update(people[:1])
        feedback_store.notify_feedback_users([u["id"] for u in get_all_user_dicts() if int(u["id"]) not in told],
                                             **notice(note["title"], note["body"]), feedback_id=f"release-{release_id}", kind="release_update")
    except Exception:
        logger.exception("Unable to send release update notifications")


def publish(data_dir, note: dict, author: str) -> int:
    with db.write_tx(data_dir) as conn:
        release_id, fixed_people = _insert(conn, note, author)
    _tell(release_id, note, fixed_people)
    return release_id


def publish_plan(data_dir, plan_id: int, *, due: bool = False) -> int | None:
    """Takes the post off the waiting list and publishes it in one step, so it can never go out twice."""
    with db.write_tx(data_dir) as conn:
        row = conn.execute(f"SELECT {FIELDS} FROM dashboard_release_plans WHERE id=?", (plan_id,)).fetchone()
        if not row or (due and not (row["publish_at"] and datetime.fromisoformat(row["publish_at"]) <= datetime.now(timezone.utc))):
            return None  # deleted, already out, or moved to later just now
        note = _row(row)
        conn.execute("DELETE FROM dashboard_release_plans WHERE id=?", (plan_id,))
        release_id, fixed_people = _insert(conn, note, note["created_by"])
    _tell(release_id, note, fixed_people)
    return release_id


def publish_due(data_dir) -> int:
    now, out = datetime.now(timezone.utc), 0
    for plan in list_plans(data_dir):
        if plan["publish_at"] and datetime.fromisoformat(plan["publish_at"]) <= now:
            out += publish_plan(data_dir, plan["id"], due=True) is not None
    return out


def run_worker(data_dir, wait=20) -> None:
    """A post whose time passed while the server was off goes out when it is back."""
    pause = threading.Event()
    while True:
        try:
            publish_due(data_dir)
        except Exception:
            logger.exception("Planned updates could not be checked")
        pause.wait(wait)
