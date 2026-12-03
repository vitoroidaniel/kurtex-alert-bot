"""Legacy recovery/test persistence of normalized case data."""
from __future__ import annotations
import json
import sqlite3

def sync_normalized_case_row(conn: sqlite3.Connection, case: dict) -> None:
    """Synchronize normalized columns and relational child tables from a case record."""
    cid = str(case.get("id") or "")
    if not cid:
        return
    try:
        rank_val = float(case.get("board_rank") or 0.0)
    except (TypeError, ValueError):
        rank_val = 0.0
    notes = [n for n in (case.get("workspace_notes") or []) if isinstance(n, dict)]
    active_notes_count = sum(1 for n in notes if not n.get("deleted_at"))
    ws_attachments = [a for a in (case.get("workspace_attachments") or []) if isinstance(a, dict) and a.get("id")]
    tg_media = case.get("media") if isinstance(case.get("media"), list) else []
    total_attachments = len(ws_attachments) + len(tg_media)

    conn.execute(
        """UPDATE cases SET
            board_stage=?,
            board_rank=?,
            priority=?,
            vehicle_type=?,
            issue_text=?,
            shop_info=?,
            amount=?,
            load_type=?,
            pickup=?,
            delivery=?,
            notes_count=?,
            attachment_count=?
           WHERE id=?""",
        (
            str(case.get("board_stage") or ""),
            rank_val,
            str(case.get("priority") or "normal"),
            str(case.get("vehicle_type") or ""),
            str(case.get("issue_text") or case.get("description") or ""),
            str(case.get("shop_info") or ""),
            str(case.get("amount") or ""),
            str(case.get("load_type") or ""),
            str(case.get("pickup") or ""),
            str(case.get("delivery") or ""),
            active_notes_count,
            total_attachments,
            cid,
        ),
    )

    for idx, n in enumerate(notes):
        nid = str(n.get("id") or f"legacy-{cid}-{idx}")
        conn.execute(
            """INSERT INTO case_notes(
                id, case_id, author_id, author_name, body, reply_to_id,
                file_ids_json, mentions_json, pinned, created_at, edited_at, deleted_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                body=excluded.body,
                file_ids_json=excluded.file_ids_json,
                pinned=excluded.pinned,
                edited_at=excluded.edited_at,
                deleted_at=excluded.deleted_at""",
            (
                nid,
                cid,
                str(n.get("author_id") or ""),
                str(n.get("author") or "Agent"),
                str(n.get("text") or ""),
                str(n["reply_to_id"]) if n.get("reply_to_id") else None,
                json.dumps(n.get("file_ids") or [], separators=(",", ":")),
                json.dumps(n.get("mentions") or [], separators=(",", ":")),
                1 if n.get("pinned") else 0,
                str(n.get("created_at") or ""),
                str(n.get("edited_at") or ""),
                str(n.get("deleted_at") or ""),
            ),
        )

    keep_att_ids = []
    for a in ws_attachments:
        aid = str(a["id"])
        keep_att_ids.append(aid)
        conn.execute(
            """INSERT INTO case_attachments(
                id, case_id, name, size, extension, category, proof_type,
                description, version_num, versions_json, uploaded_by, uploaded_by_id, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                size=excluded.size,
                extension=excluded.extension,
                category=excluded.category,
                proof_type=excluded.proof_type,
                description=excluded.description,
                version_num=excluded.version_num,
                versions_json=excluded.versions_json""",
            (
                aid,
                cid,
                str(a.get("name") or ""),
                int(a.get("size") or 0),
                str(a.get("extension") or ""),
                str(a.get("category") or "attachment"),
                str(a.get("proof_type") or ""),
                str(a.get("description") or ""),
                int(a.get("version_num") or 1),
                json.dumps(a.get("versions") or [], ensure_ascii=False, separators=(",", ":")),
                str(a.get("uploaded_by") or ""),
                str(a.get("uploaded_by_id") or ""),
                str(a.get("created_at") or ""),
            ),
        )
    if keep_att_ids:
        placeholders = ",".join("?" for _ in keep_att_ids)
        conn.execute(
            f"DELETE FROM case_attachments WHERE case_id=? AND id NOT IN ({placeholders})",
            [cid, *keep_att_ids],
        )
    else:
        conn.execute("DELETE FROM case_attachments WHERE case_id=?", (cid,))


def append_case_event(
    conn: sqlite3.Connection,
    case_id: str,
    event_type: str,
    actor_id: str = "",
    actor_name: str = "",
    summary: dict | None = None,
    created_at: str = "",
) -> int:
    """Append an immutable event to the delta stream and return the new cursor ID."""
    cur = conn.execute(
        """INSERT INTO case_events(case_id, event_type, actor_id, actor_name, summary_json, created_at)
           VALUES(?,?,?,?,?,?)""",
        (
            str(case_id or ""),
            str(event_type or "updated"),
            str(actor_id or ""),
            str(actor_name or ""),
            json.dumps(summary or {}, separators=(",", ":"), default=str),
            str(created_at or ""),
        ),
    )
    return int(cur.lastrowid or 0)
