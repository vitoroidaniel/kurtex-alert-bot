"""Shared ephemeral workspace presence, with automatic 50-second expiry."""
from __future__ import annotations
import json
import re
import time
from backend.storage import db
from backend.infrastructure.redis_presence import configured_presence


def _redis_error(exc):
    from redis.exceptions import RedisError
    return isinstance(exc, RedisError)

_TABLE = '''CREATE TABLE IF NOT EXISTS workspace_presence (
 session_id TEXT PRIMARY KEY,
 user_id INTEGER NOT NULL,
 user_name TEXT NOT NULL,
 action TEXT NOT NULL,
 case_id TEXT NOT NULL DEFAULT '',
 field TEXT NOT NULL DEFAULT '',
 draft TEXT NOT NULL DEFAULT '',
 updated_at REAL NOT NULL,
 expires_at REAL NOT NULL
)'''
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
ACTIONS = frozenset(("viewing", "editing", "dragging", "idle", "left"))
_ACTIVE_ACTIONS = frozenset(("viewing", "editing", "dragging", "idle"))
_ACTION_RANK = {"editing": 4, "dragging": 3, "viewing": 2, "idle": 1}


_ENSURED_DIRS: set[str] = set()


def _ensure_table(conn, data_dir=None):
    key = str(db.get_data_dir(data_dir).resolve())
    if key in _ENSURED_DIRS:
        return
    conn.execute(_TABLE)
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(workspace_presence)").fetchall()}
    if "draft" not in cols:
        conn.execute("ALTER TABLE workspace_presence ADD COLUMN draft TEXT NOT NULL DEFAULT ''")
    _ENSURED_DIRS.add(key)


def workspace_scope(workspace=None, field=""):
    """Use the existing dashboard context namespace for legacy clients too."""
    scope = str(workspace or ("dashboard" if str(field).startswith("dashboard:") else "live_board"))
    if scope not in ("dashboard", "live_board"):
        raise ValueError("Invalid presence workspace.")
    return scope


def _hidden(user_id, data_dir=None):
    with db.read_conn(data_dir) as conn:
        row = conn.execute("SELECT data_json FROM preferences WHERE user_id=?", (str(user_id),)).fetchone()
    try:
        return (json.loads(row["data_json"]).get("interface") or {}).get("showOnline") is False if row else False
    except (ValueError, AttributeError):
        return False


def heartbeat(session_id, user_id, user_name, action="idle", case_id="", field="", data_dir=None, draft="", *, workspace=None):
    if not isinstance(session_id, str) or not _UUID.fullmatch(session_id):
        raise ValueError("Invalid board session.")
    if action not in ACTIONS:
        raise ValueError("Invalid collaboration activity.")
    scope = workspace_scope(workspace, field)
    if action == "left":
        remove_session(session_id, data_dir=data_dir, user_id=user_id)
        return
    if scope == "dashboard":
        page = str(field or "").removeprefix("dashboard:")[:48]
        field, case_id, draft, action = "dashboard:" + page, "", "", "idle"
    elif str(field).startswith("dashboard:"):
        raise ValueError("Invalid board activity context.")
    if len(str(case_id)) > 100 or len(str(field)) > 60:
        raise ValueError("Invalid collaboration context.")
    if action not in ("editing", "dragging") and _hidden(user_id, data_dir):
        # Hidden in Settings. Someone who changes a case still shows, so two people don't change the same one.
        remove_session(session_id, data_dir=data_dir, user_id=user_id)
        return
    clean_draft = str(draft or "").strip()[:240]
    now = time.time()
    redis = configured_presence()
    if redis is not None:
        try:
            redis.heartbeat(session_id, {"user_id": str(int(user_id)), "user_name": str(user_name)[:70],
                                        "action": action, "case_id": str(case_id), "field": str(field),
                                        "draft": clean_draft, "workspace": scope})
        except Exception as exc:
            if not _redis_error(exc):
                raise
        return
    with db.write_tx(data_dir) as conn:
        _ensure_table(conn, data_dir)
        conn.execute("DELETE FROM workspace_presence WHERE expires_at < ?", (now,))
        conn.execute(
            "INSERT INTO workspace_presence(session_id,user_id,user_name,action,case_id,field,draft,updated_at,expires_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
            "user_id=excluded.user_id,user_name=excluded.user_name,action=excluded.action,"
            "case_id=excluded.case_id,field=excluded.field,draft=excluded.draft,"
            "updated_at=excluded.updated_at,expires_at=excluded.expires_at "
            "WHERE workspace_presence.user_id=excluded.user_id",
            (session_id, user_id, str(user_name)[:70], action, str(case_id), str(field), clean_draft, now, now + 50)
        )


def remove_session(session_id, data_dir=None, *, user_id=None):
    """Remove an ephemeral session immediately when a realtime socket closes."""
    if not isinstance(session_id, str) or not _UUID.fullmatch(session_id):
        return
    redis = configured_presence()
    if redis is not None:
        try:
            redis.remove(session_id, user_id)
        except Exception as exc:
            if not _redis_error(exc):
                raise
        return
    with db.write_tx(data_dir) as conn:
        _ensure_table(conn, data_dir)
        if user_id is None:
            conn.execute("DELETE FROM workspace_presence WHERE session_id=?", (session_id,))
        else:
            conn.execute("DELETE FROM workspace_presence WHERE session_id=? AND user_id=?", (session_id, user_id))


def snapshot(current_user, data_dir=None, *, include_activity: bool = True, workspace="live_board"):
    scope = workspace_scope(workspace)
    now = time.time()
    redis = configured_presence()
    if redis is not None:
        try:
            rows = redis.rows(scope)
        except Exception as exc:
            if not _redis_error(exc):
                raise
            return {"workspace": scope, "online": 0, "editing": 0, "peers": [], "members": [], "degraded": True}
    else:
        with db.read_conn(data_dir) as conn:
            try:
                rows = conn.execute(
                    "SELECT user_id,user_name,action,case_id,field,draft,updated_at FROM workspace_presence "
                    "WHERE expires_at >= ? AND (field LIKE ?) = ? ORDER BY updated_at DESC",
                    (now, "dashboard:%", int(scope == "dashboard"))
                ).fetchall()
            except Exception:
                return {"workspace": scope, "online": 0, "editing": 0, "peers": [], "members": []}
    unique = {}
    for row in rows:
        uid = int(row["user_id"])
        act = str(row["action"] or "idle")
        if act not in _ACTIVE_ACTIONS:
            continue
        rank = _ACTION_RANK.get(act, 1) if include_activity else 1
        upd = float(row["updated_at"] or 0.0)
        prev = unique.get(uid)
        if not prev or rank > prev["_rank"] or (rank == prev["_rank"] and upd > prev["_upd"]):
            unique[uid] = {
                "user_id": uid,
                "name": row["user_name"],
                "action": act if include_activity else "idle",
                "case_id": row["case_id"] if include_activity else "",
                "field": row["field"] if include_activity else "",
                "draft": (row["draft"] or "") if include_activity else "",
                "updated_at": upd,
                "_rank": rank,
                "_upd": upd,
            }
    ordered = sorted(
        unique.values(),
        key=lambda item: (-item["_rank"], str(item["name"] or "").casefold(), item["user_id"]),
    )
    members = [
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in ordered
    ]
    peers = [p for p in members if int(p["user_id"]) != int(current_user)]
    editing = sum(1 for p in members if p.get("action") == "editing") if include_activity else 0
    return {
        "workspace": scope,
        "online": len(members),
        "editing": editing,
        "peers": peers,
        "members": members,
    }
