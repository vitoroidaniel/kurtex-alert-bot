"""Shared compact board projection; no storage or Flask dependencies."""

def _agent_key(value):
    raw = str(value or "").strip()
    return str(int(raw)) if raw.isdecimal() else raw

def summarize_board_case(c, roster_by_id, *, actor, serialize_case, can_manage, can_move, can_edit, delete_permissions, revision):
    summary = serialize_case(c)
    assigned = roster_by_id.get(_agent_key(c.get("agent_id")))
    if assigned:
        name = str(assigned.get("name") or "").strip()
        if name and not name.isdecimal():
            summary["agent"] = name
        username = str(assigned.get("username") or "").strip().lstrip("@")
        if username and not username.isdecimal():
            summary["agent_username"] = username
    elif c.get("agent_id") is None or str(c.get("agent_id") or "").strip() == "":
        summary["agent"] = "Unassigned"
    elif str(summary.get("agent") or "").strip().isdecimal():
        summary["agent"] = "Unknown agent"
    summary["reported_at"] = c.get("reported_at") or c.get("opened_at") or ""
    summary["opened_at"] = c.get("opened_at") or ""
    summary["board_rank"] = float(c.get("board_rank") or 0.0)
    summary["revision"] = revision(c)
    summary["can_manage"] = can_manage(c, actor)
    summary["can_edit"] = can_edit(c, actor)
    summary["can_reassign"] = can_move(c, actor)
    summary["can_comment"] = (not summary.get("is_test")) or (str(actor.get("role") or "").lower() == "developer")
    can_del_board, can_del_perm = delete_permissions(c, actor)
    summary["can_delete_board"] = can_del_board
    summary["can_delete_permanent"] = can_del_perm
    active_notes = [
        n
        for n in (c.get("workspace_notes") or [])
        if isinstance(n, dict) and not n.get("deleted_at")
    ]
    human_notes = [
        n
        for n in active_notes
        if str(n.get("author_id") or "").strip() != "system" and not n.get("system")
    ]
    summary["notes_count"] = int(
        bool(c.get("comments") or (c.get("notes") and c.get("notes") != "case reported"))
    ) + len(active_notes)
    summary["note_markers"] = [
        {"at": str(n.get("created_at") or ""), "aid": str(n.get("author_id") or "")}
        for n in human_notes[-20:]
        if n.get("created_at")
    ]
    if human_notes:
        last_aid = str(human_notes[-1].get("author_id") or "")
        last_author_rec = roster_by_id.get(_agent_key(last_aid))
        last_canon_name = str((last_author_rec or {}).get("name") or "").strip()
        summary["last_note_at"] = str(human_notes[-1].get("created_at") or "")
        summary["last_note_author_id"] = last_aid
        summary["last_note_author"] = last_canon_name or str(human_notes[-1].get("author") or "")
    else:
        summary["last_note_at"] = ""
        summary["last_note_author_id"] = ""
        summary["last_note_author"] = ""
    latest = human_notes[-1] if human_notes else {}
    summary["last_note_text"] = str(
        latest.get("text") or ("Attachment" if latest.get("attachments") else "")
        or c.get("comments") or (c.get("notes") if c.get("notes") != "case reported" else "") or ""
    )[:500]
    summary["notes_search"] = " ".join(
        str(n.get("text") or "").strip()
        for n in active_notes
        if n.get("text")
    )[:800]
    summary["files_search"] = " ".join(
        str(f.get("name") or "").strip()
        for f in (c.get("workspace_attachments") or [])
        if isinstance(f, dict) and f.get("name")
    )[:400]
    summary["proofs_count"] = sum(
        1
        for f in (c.get("workspace_attachments") or [])
        if isinstance(f, dict) and str(f.get("category") or "").lower() == "proof"
    )
    return summary

