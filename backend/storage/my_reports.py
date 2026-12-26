"""What the person who sent a report sees and can do: unread answers, reopening, editing,
withdrawing, known problems, and the update that fixed a report."""

from __future__ import annotations

import json

from backend.core.app_time import utc_now
from backend.storage import db, feedback_store

WITHDRAWN = "Withdrawn by the person who sent it."
FIELDS = ("id", "user_id", "user_name", "username", "category", "message", "status", "created_at", "updated_at",
          "admin_note", "resolution_reason", "resolved_by", "resolved_at", "diagnostics", "assigned_to", "fixed_in")


def _dir():
    return feedback_store._storage_dir()


def add_event(conn, feedback_id: str, kind: str, *, note: str = "", actor_id: str = "", actor_name: str = "", team: bool = False, at: str = "") -> None:
    conn.execute(
        "INSERT INTO bot_feedback_events(feedback_id,kind,note,actor_id,actor_name,by_team,created_at) VALUES(?,?,?,?,?,?,?)",
        (feedback_id, kind, str(note)[:1200], str(actor_id), str(actor_name)[:120], int(team), at or utc_now().isoformat()),
    )


def list_events(feedback_id: str) -> list[dict]:
    with db.read_conn(_dir()) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id,kind,note,actor_name,by_team,created_at FROM bot_feedback_events WHERE feedback_id=? ORDER BY created_at,id", (feedback_id,))]


def list_mine(user_id: int, limit: int = 30) -> dict:
    """Newest first. `total` says how many more there are."""
    with db.read_conn(_dir()) as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM bot_feedback WHERE user_id=? AND hidden_at=''", (int(user_id),)).fetchone()["n"]
        rows = conn.execute("SELECT * FROM bot_feedback WHERE user_id=? AND hidden_at='' ORDER BY created_at DESC LIMIT ?",
                            (int(user_id), min(max(int(limit), 1), 500))).fetchall()
        items = []
        for row in rows:
            full = feedback_store._row_to_dict(row)
            item = {k: full[k] for k in FIELDS}
            last = conn.execute("SELECT sender_role,message,media_type,created_at FROM bot_feedback_messages WHERE feedback_id=? ORDER BY id DESC LIMIT 1", (full["id"],)).fetchone()
            item["last_message"] = {"team": last["sender_role"] == "manager", "text": str(last["message"])[:200], "file": bool(last["media_type"]), "created_at": last["created_at"]} if last else None
            item["answered"] = bool(conn.execute("SELECT 1 FROM bot_feedback_messages WHERE feedback_id=? AND sender_role='manager' LIMIT 1", (full["id"],)).fetchone())
            started = conn.execute("SELECT created_at FROM bot_feedback_events WHERE feedback_id=? AND kind='in_progress' ORDER BY id DESC LIMIT 1", (full["id"],)).fetchone()
            item["started_at"] = started["created_at"] if started else ""
            item["unread"] = _news_at(conn, full["id"]) > str(row["reporter_seen_at"] or "")
            fixed = conn.execute("SELECT id,title FROM dashboard_release_notes WHERE id=?", (int(full["fixed_in"]),)).fetchone() if full["fixed_in"].isdigit() else None
            item["fixed_in"] = dict(fixed) if fixed else None
            items.append(item)
    return {"items": items, "total": int(total), "unread": count_unread(user_id)}


def _news_at(conn, feedback_id: str) -> str:
    """When the team last wrote or changed the status."""
    row = conn.execute(
        "SELECT MAX(t) AS t FROM (SELECT MAX(created_at) AS t FROM bot_feedback_messages WHERE feedback_id=? AND sender_role='manager' "
        "UNION ALL SELECT MAX(created_at) FROM bot_feedback_events WHERE feedback_id=? AND by_team=1)", (feedback_id, feedback_id)).fetchone()
    return str(row["t"] or "")


def count_unread(user_id: int) -> int:
    with db.read_conn(_dir()) as conn:
        rows = conn.execute("SELECT id,reporter_seen_at FROM bot_feedback WHERE user_id=? AND hidden_at=''", (int(user_id),)).fetchall()
        return sum(_news_at(conn, r["id"]) > str(r["reporter_seen_at"] or "") for r in rows)


def mark_seen(feedback_id: str, user_id: int) -> bool:
    """The report was read, so its notifications are read too."""
    with db.write_tx(_dir()) as conn:
        done = conn.execute("UPDATE bot_feedback SET reporter_seen_at=? WHERE id=? AND user_id=?", (utc_now().isoformat(), feedback_id, int(user_id))).rowcount
        if done:
            for alert in conn.execute("SELECT id,data_json FROM notifications WHERE user_key=? AND seen=0", (str(int(user_id)),)).fetchall():
                data = json.loads(alert["data_json"])
                if data.get("report_id") == feedback_id:
                    data["seen"] = True
                    conn.execute("UPDATE notifications SET seen=1, data_json=? WHERE id=?", (json.dumps(data, ensure_ascii=False, separators=(",", ":")), alert["id"]))
    return bool(done)


def _own(conn, feedback_id: str, user_id: int):
    row = conn.execute("SELECT * FROM bot_feedback WHERE id=? AND user_id=?", (feedback_id, int(user_id))).fetchone()
    if not row:
        raise LookupError("Report not found.")
    return row


def reopen(feedback_id: str, user_id: int, name: str, message: str = "") -> None:
    """The same report goes on, with everything written before."""
    words, now = str(message or "").strip()[:3000], utc_now().isoformat()
    with db.write_tx(_dir()) as conn:
        row = _own(conn, feedback_id, user_id)
        if row["status"] != "resolved":
            raise ValueError("This report is already open.")
        # Reports solved before events existed keep how they were solved.
        if not conn.execute("SELECT 1 FROM bot_feedback_events WHERE feedback_id=? AND kind IN ('resolved','withdrawn') AND created_at>=?", (feedback_id, row["resolved_at"] or "9")).fetchone():
            add_event(conn, feedback_id, "resolved", note=row["resolution_reason"], actor_name=row["resolved_by"], at=row["resolved_at"] or row["updated_at"])
        conn.execute("UPDATE bot_feedback SET status='open',resolution_reason='',resolved_by='',resolved_at='',fixed_in='',hidden_at='',updated_at=? WHERE id=?", (now, feedback_id))
        add_event(conn, feedback_id, "reopened", actor_id=str(user_id), actor_name=name, at=now)
        if words:
            conn.execute("INSERT INTO bot_feedback_messages(feedback_id,author_id,author_name,sender_role,message,created_at) VALUES(?,?,?,'reporter',?,?)",
                         (feedback_id, str(user_id), name[:120], words, utc_now().isoformat()))
        db.bump_version(conn, "feedback_version")


def edit(feedback_id: str, user_id: int, name: str, message: str, category: str) -> None:
    words = str(message or "").strip()
    if not 5 <= len(words) <= 3000:
        raise ValueError("Describe the issue in 5 to 3000 characters.")
    if category not in feedback_store.VALID_CATEGORIES:
        raise ValueError("Choose what the report is about.")
    now = utc_now().isoformat()
    with db.write_tx(_dir()) as conn:
        row = _own(conn, feedback_id, user_id)
        if row["status"] == "resolved":
            raise ValueError("Open the report again to change it.")
        if row["message"] == words and row["category"] == category:
            return
        conn.execute("UPDATE bot_feedback SET message=?,category=?,updated_at=? WHERE id=?", (words, category, now, feedback_id))
        add_event(conn, feedback_id, "edited", actor_id=str(user_id), actor_name=name, at=now)
        db.bump_version(conn, "feedback_version")


def withdraw(feedback_id: str, user_id: int, name: str) -> None:
    now = utc_now().isoformat()
    with db.write_tx(_dir()) as conn:
        row = _own(conn, feedback_id, user_id)
        if row["status"] == "resolved":
            raise ValueError("This report is already resolved.")
        conn.execute("UPDATE bot_feedback SET status='resolved',resolution_reason=?,resolved_by=?,resolved_at=?,known_title='',updated_at=? WHERE id=?", (WITHDRAWN, name[:120], now, now, feedback_id))
        add_event(conn, feedback_id, "withdrawn", actor_id=str(user_id), actor_name=name, at=now)
        db.bump_version(conn, "feedback_version")


def hide(feedback_id: str, user_id: int) -> None:
    """Off the person's list. The team keeps the report, and an answer brings it back."""
    with db.write_tx(_dir()) as conn:
        row = _own(conn, feedback_id, user_id)
        if row["status"] != "resolved":
            raise ValueError("Withdraw the report first.")
        conn.execute("UPDATE bot_feedback SET hidden_at=? WHERE id=?", (utc_now().isoformat(), feedback_id))


def list_known(user_id: int) -> list[dict]:
    """Problems the team already knows about, in the team's own words. Never what a person wrote."""
    with db.read_conn(_dir()) as conn:
        return [{"id": r["id"], "title": r["known_title"], "status": r["status"], "since": r["created_at"], "own": int(r["user_id"]) == int(user_id), "me_too": bool(r["mine"]), "people": int(r["n"]) + 1}
                for r in conn.execute(
                    "SELECT f.*,(SELECT COUNT(*) FROM bot_feedback_followers x WHERE x.feedback_id=f.id) AS n,"
                    "EXISTS(SELECT 1 FROM bot_feedback_followers x WHERE x.feedback_id=f.id AND x.user_id=?) AS mine "
                    "FROM bot_feedback f WHERE f.known_title!='' AND f.status!='resolved' ORDER BY n DESC,f.updated_at DESC LIMIT 20", (int(user_id),))]


def follow(feedback_id: str, user_id: int, on: bool) -> None:
    with db.write_tx(_dir()) as conn:
        row = conn.execute("SELECT user_id FROM bot_feedback WHERE id=? AND known_title!='' AND status!='resolved'", (feedback_id,)).fetchone()
        if not row or int(row["user_id"]) == int(user_id):
            raise LookupError("That problem is no longer on the list.")
        if on:
            conn.execute("INSERT INTO bot_feedback_followers(feedback_id,user_id,created_at) VALUES(?,?,?) ON CONFLICT DO NOTHING", (feedback_id, int(user_id), utc_now().isoformat()))
        else:
            conn.execute("DELETE FROM bot_feedback_followers WHERE feedback_id=? AND user_id=?", (feedback_id, int(user_id)))


def followers(feedback_id: str) -> list[int]:
    with db.read_conn(_dir()) as conn:
        return [int(r["user_id"]) for r in conn.execute("SELECT user_id FROM bot_feedback_followers WHERE feedback_id=?", (feedback_id,))]


def link_fixed(conn, release_id: int, ids) -> dict:
    """Reports an update fixed. Returns who to tell, by report."""
    tell = {}
    for fid in list(dict.fromkeys(str(i) for i in ids))[:50]:
        row = conn.execute("SELECT user_id FROM bot_feedback WHERE id=? AND status='resolved'", (fid,)).fetchone()
        if row:
            conn.execute("UPDATE bot_feedback SET fixed_in=? WHERE id=?", (str(release_id), fid))
            tell[fid] = [int(row["user_id"])] + [int(r["user_id"]) for r in conn.execute("SELECT user_id FROM bot_feedback_followers WHERE feedback_id=?", (fid,))]
    return tell


def fixed_for(user_id: int) -> dict:
    """The person's own reports, by the update that fixed them."""
    found: dict = {}
    with db.read_conn(_dir()) as conn:
        for r in conn.execute("SELECT id,message,fixed_in FROM bot_feedback WHERE user_id=? AND fixed_in!='' AND hidden_at=''", (int(user_id),)):
            found.setdefault(r["fixed_in"], []).append({"id": r["id"], "message": str(r["message"])[:200]})
    return found
