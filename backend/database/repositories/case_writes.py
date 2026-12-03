"""Native case persistence within the caller's existing ordered transaction.
The case row, normalized children, event and version commit atomically.
"""
import json

def extract_case_columns(case: dict) -> tuple:
    agent_id = case.get("agent_id")
    try:
        agent_id_val = int(agent_id) if agent_id is not None and str(agent_id).strip() != "" else None
    except (TypeError, ValueError):
        agent_id_val = None
    msg_id = case.get("report_msg_id")
    try:
        msg_id_val = int(msg_id) if msg_id is not None else None
    except (TypeError, ValueError):
        msg_id_val = None
    return (
        str(case.get("id") or ""),
        str(case.get("status") or "open"),
        agent_id_val,
        str(case.get("opened_at") or ""),
        case.get("assigned_at"),
        case.get("reported_at"),
        case.get("closed_at"),
        case.get("updated_at"),
        msg_id_val,
        str(case.get("unit_number") or ""),
        str(case.get("driver_name") or ""),
        str(case.get("group_name") or ""),
        str(case.get("source") or "telegram"),
        case.get("workspace_request_id"),
        str(case["created_by_id"]) if case.get("created_by_id") is not None else None,
        json.dumps(case, separators=(",", ":"), default=str),
    )


def sync_normalized_case_row(conn, case: dict) -> None:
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
            board_stage=%s,
            board_rank=%s,
            priority=%s,
            vehicle_type=%s,
            issue_text=%s,
            shop_info=%s,
            amount=%s,
            load_type=%s,
            pickup=%s,
            delivery=%s,
            notes_count=%s,
            attachment_count=%s
           WHERE id=%s""",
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
            ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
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
            ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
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
        placeholders = ",".join("%s" for _ in keep_att_ids)
        conn.execute(
            f"DELETE FROM case_attachments WHERE case_id=%s AND id NOT IN ({placeholders})",
            [cid, *keep_att_ids],
        )
    else:
        conn.execute("DELETE FROM case_attachments WHERE case_id=%s", (cid,))


def append_case_event(
    conn,
    case_id: str,
    event_type: str,
    actor_id: str = "",
    actor_name: str = "",
    summary: dict | None = None,
    created_at: str = "",
) -> int:
    """Allocate event IDs in commit order, even for independent case writers."""
    # Acquired only after the case/children update. Held until commit; a later
    # transaction cannot publish a higher cursor ahead of an uncommitted event.
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex-core-case-events-v1',0))")
    cur = conn.execute(
        """INSERT INTO case_events(case_id, event_type, actor_id, actor_name, summary_json, created_at)
           VALUES(%s,%s,%s,%s,%s,%s) RETURNING id""",
        (
            str(case_id or ""),
            str(event_type or "updated"),
            str(actor_id or ""),
            str(actor_name or ""),
            json.dumps(summary or {}, separators=(",", ":"), default=str),
            str(created_at or ""),
        ),
    )
    return int(cur.fetchone()[0])


def persist_case(
    conn,
    case: dict,
    *,
    event_type: str = "updated",
    actor_id: str = "",
    actor_name: str = "",
) -> None:
    cols = extract_case_columns(case)
    conn.execute(
        """INSERT INTO cases(
            id, status, agent_id, opened_at, assigned_at, reported_at,
            closed_at, updated_at, report_msg_id, unit_number,
            driver_name, group_name, source, workspace_request_id,
            created_by_id, data_json
        ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(id) DO UPDATE SET
            status=excluded.status,
            agent_id=excluded.agent_id,
            opened_at=excluded.opened_at,
            assigned_at=excluded.assigned_at,
            reported_at=excluded.reported_at,
            closed_at=excluded.closed_at,
            updated_at=excluded.updated_at,
            report_msg_id=excluded.report_msg_id,
            unit_number=excluded.unit_number,
            driver_name=excluded.driver_name,
            group_name=excluded.group_name,
            source=excluded.source,
            workspace_request_id=excluded.workspace_request_id,
            created_by_id=excluded.created_by_id,
            data_json=excluded.data_json""",
        cols,
    )
    sync_normalized_case_row(conn, case)
    append_case_event(
        conn,
        str(case.get("id") or ""),
        event_type,
        actor_id=actor_id,
        actor_name=actor_name,
        summary={
            "status": str(case.get("status") or ""),
            "agent_id": case.get("agent_id"),
            "board_stage": str(case.get("board_stage") or ""),
            "board_rank": float(case.get("board_rank") or 0.0),
            "priority": str(case.get("priority") or "normal"),
            "unit_number": str(case.get("unit_number") or ""),
        },
        created_at=str(case.get("updated_at") or case.get("opened_at") or ""),
    )
    conn.execute("""INSERT INTO meta(key,value) VALUES ('cases_version','1')
        ON CONFLICT(key) DO UPDATE SET value=(meta.value::bigint+1)::text""")




def select_case_payload(conn, case_id):
    """Read a case inside its existing write transaction."""
    if getattr(conn, "postgres", False):
        row = conn.raw.execute("SELECT data_json FROM cases WHERE id=%s", (case_id,)).fetchone()
        return {"data_json": row[0]} if row else None
    return conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()


def remove_case_alert(conn, case_id):
    if getattr(conn, "postgres", False):
        return conn.raw.execute("DELETE FROM active_alerts WHERE alert_id=%s", (case_id,))
    return conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (case_id,))
