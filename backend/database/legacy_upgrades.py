"""Versioned historical SQLite schema upgrades for offline recovery."""
from __future__ import annotations
import json
import sqlite3

def _migrate_bot_feedback_columns(conn: sqlite3.Connection) -> None:
    """Add private notes and resolution reason to existing volumes, without data loss."""
    existing = {str(row["name"]) for row in conn.execute("PRAGMA table_info(bot_feedback)")}
    for name in ("internal_note", "resolution_reason", "diagnostics", "assigned_to", "resolved_at"):
        if name not in existing:
            default = "'{ }'".replace(" ", "") if name == "diagnostics" else "''"
            conn.execute(f"ALTER TABLE bot_feedback ADD COLUMN {name} TEXT NOT NULL DEFAULT {default}")
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_feedback_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feedback_id TEXT NOT NULL,
        author_id TEXT NOT NULL,
        author_name TEXT NOT NULL DEFAULT '',
        sender_role TEXT NOT NULL,
        message TEXT NOT NULL DEFAULT '',
        media_type TEXT NOT NULL DEFAULT '',
        telegram_file_id TEXT NOT NULL DEFAULT '',
        file_name TEXT NOT NULL DEFAULT '',
        mime_type TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        FOREIGN KEY(feedback_id) REFERENCES bot_feedback(id) ON DELETE CASCADE
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS dashboard_release_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_release_notes_recent ON dashboard_release_notes(id DESC)")
    conn.execute("""CREATE TABLE IF NOT EXISTS feedback_private_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feedback_id TEXT NOT NULL REFERENCES bot_feedback(id) ON DELETE CASCADE,
        author_id TEXT NOT NULL,
        author_name TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        file_key TEXT NOT NULL DEFAULT '',
        file_name TEXT NOT NULL DEFAULT '',
        mime_type TEXT NOT NULL DEFAULT '',
        pinned INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        edited_at TEXT NOT NULL DEFAULT ''
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS feedback_note_reactions (
        note_id INTEGER NOT NULL REFERENCES feedback_private_notes(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL,
        vote INTEGER NOT NULL CHECK(vote IN (-1,1)),
        PRIMARY KEY(note_id,user_id)
    )""")
    note_cols={str(row["name"]) for row in conn.execute("PRAGMA table_info(feedback_private_notes)")}
    if "edited_at" not in note_cols:
        conn.execute("ALTER TABLE feedback_private_notes ADD COLUMN edited_at TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_feedback_private_notes_thread ON feedback_private_notes(feedback_id,pinned DESC,id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_feedback_messages_thread ON bot_feedback_messages(feedback_id, id)")
    # Existing Telegram screenshot IDs remain readable; new website uploads are stored on the persistent volume.
    message_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(bot_feedback_messages)")}
    if "local_file_key" not in message_cols:
        conn.execute("ALTER TABLE bot_feedback_messages ADD COLUMN local_file_key TEXT NOT NULL DEFAULT ''")


_LIVE_BOARD_SCHEMA_VERSION = "7"


def _migrate_proofs_to_invoices(conn: sqlite3.Connection, *, bump_version) -> None:
    rows = conn.execute(
        """SELECT id, data_json FROM cases
           WHERE json_valid(data_json) AND EXISTS (
               SELECT 1 FROM json_each(cases.data_json, '$.workspace_attachments') AS file
               WHERE lower(trim(json_extract(cases.data_json, file.fullkey || '.category'))) = 'proof'
                 AND coalesce(json_extract(cases.data_json, file.fullkey || '.proof_type'), '') <> 'invoice'
           )"""
    ).fetchall()
    for row in rows:
        case = json.loads(row["data_json"])
        for attachment in case["workspace_attachments"]:
            if isinstance(attachment, dict) and str(attachment.get("category") or "").strip().lower() == "proof":
                attachment["proof_type"] = "invoice"
        conn.execute(
            "UPDATE cases SET data_json=? WHERE id=?",
            (json.dumps(case, ensure_ascii=False, separators=(",", ":")), row["id"]),
        )
    normalized = conn.execute(
        "UPDATE case_attachments SET proof_type='invoice' WHERE lower(trim(category))='proof' AND proof_type<>'invoice'"
    )
    if rows or normalized.rowcount:
        bump_version(conn, "cases_version")


def _migrate_live_board_schema(conn: sqlite3.Connection, *, sync_normalized_case_row, bump_version) -> None:
    """Create normalized Live Board tables, fractional ranking columns, and delta event log."""
    case_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(cases)")}
    additions = (
        ("board_stage", "TEXT NOT NULL DEFAULT ''"),
        ("board_rank", "REAL NOT NULL DEFAULT 0"),
        ("priority", "TEXT NOT NULL DEFAULT 'normal'"),
        ("vehicle_type", "TEXT NOT NULL DEFAULT ''"),
        ("issue_text", "TEXT NOT NULL DEFAULT ''"),
        ("shop_info", "TEXT NOT NULL DEFAULT ''"),
        ("amount", "TEXT NOT NULL DEFAULT ''"),
        ("load_type", "TEXT NOT NULL DEFAULT ''"),
        ("pickup", "TEXT NOT NULL DEFAULT ''"),
        ("delivery", "TEXT NOT NULL DEFAULT ''"),
        ("notes_count", "INTEGER NOT NULL DEFAULT 0"),
        ("attachment_count", "INTEGER NOT NULL DEFAULT 0"),
    )
    for col_name, col_def in additions:
        if col_name not in case_cols:
            conn.execute(f"ALTER TABLE cases ADD COLUMN {col_name} {col_def}")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_live_board ON cases(status, closed_at, board_stage, agent_id, board_rank ASC, reported_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_unit_search ON cases(unit_number, driver_name, priority)")

    conn.execute("""CREATE TABLE IF NOT EXISTS case_notes (
        id            TEXT PRIMARY KEY,
        case_id       TEXT NOT NULL,
        author_id     TEXT NOT NULL DEFAULT '',
        author_name   TEXT NOT NULL DEFAULT '',
        body          TEXT NOT NULL DEFAULT '',
        reply_to_id   TEXT,
        file_ids_json TEXT NOT NULL DEFAULT '[]',
        mentions_json TEXT NOT NULL DEFAULT '[]',
        pinned        INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL DEFAULT '',
        edited_at     TEXT NOT NULL DEFAULT '',
        deleted_at    TEXT NOT NULL DEFAULT ''
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_case_notes_case ON case_notes(case_id, pinned DESC, created_at ASC)")

    conn.execute("""CREATE TABLE IF NOT EXISTS case_attachments (
        id             TEXT PRIMARY KEY,
        case_id        TEXT NOT NULL,
        name           TEXT NOT NULL DEFAULT '',
        size           INTEGER NOT NULL DEFAULT 0,
        extension      TEXT NOT NULL DEFAULT '',
        category       TEXT NOT NULL DEFAULT 'attachment',
        proof_type     TEXT NOT NULL DEFAULT '',
        description    TEXT NOT NULL DEFAULT '',
        version_num    INTEGER NOT NULL DEFAULT 1,
        versions_json  TEXT NOT NULL DEFAULT '[]',
        uploaded_by    TEXT NOT NULL DEFAULT '',
        uploaded_by_id TEXT NOT NULL DEFAULT '',
        created_at     TEXT NOT NULL DEFAULT ''
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_case_attachments_case ON case_attachments(case_id, created_at DESC)")
    att_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(case_attachments)")}
    if "version_num" not in att_cols:
        conn.execute("ALTER TABLE case_attachments ADD COLUMN version_num INTEGER NOT NULL DEFAULT 1")
    if "versions_json" not in att_cols:
        conn.execute("ALTER TABLE case_attachments ADD COLUMN versions_json TEXT NOT NULL DEFAULT '[]'")

    conn.execute("""CREATE TABLE IF NOT EXISTS case_events (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        case_id      TEXT NOT NULL,
        event_type   TEXT NOT NULL,
        actor_id     TEXT NOT NULL DEFAULT '',
        actor_name   TEXT NOT NULL DEFAULT '',
        summary_json TEXT NOT NULL DEFAULT '{}',
        created_at   TEXT NOT NULL DEFAULT ''
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_case_events_cursor ON case_events(id ASC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_case_events_case ON case_events(case_id, id DESC)")

    conn.execute("""CREATE TABLE IF NOT EXISTS workspace_move_receipts (
        actor_id TEXT NOT NULL,
        operation_id TEXT NOT NULL,
        case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        PRIMARY KEY (actor_id, operation_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_workspace_move_receipt_expiry ON workspace_move_receipts(expires_at)")

    conn.execute("""CREATE TABLE IF NOT EXISTS workspace_presence (
        session_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        user_name TEXT NOT NULL,
        action TEXT NOT NULL,
        case_id TEXT NOT NULL DEFAULT '',
        field TEXT NOT NULL DEFAULT '',
        draft TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )""")
    pres_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(workspace_presence)")}
    if "draft" not in pres_cols:
        conn.execute("ALTER TABLE workspace_presence ADD COLUMN draft TEXT NOT NULL DEFAULT ''")

    done_row = conn.execute("SELECT value FROM meta WHERE key='live_board_normalized_v1'").fetchone()
    if not (done_row and done_row["value"] == "1"):
        # Only normalize active reported cases (typically ~20-50 rows) during startup
        # so 6,000+ historical closed cases never lock SQLite inside BEGIN IMMEDIATE.
        rows = conn.execute(
            "SELECT id, data_json FROM cases WHERE status='reported' AND (closed_at IS NULL OR closed_at='') LIMIT 250"
        ).fetchall()
        for r in rows:
            try:
                c = json.loads(r["data_json"])
                if isinstance(c, dict):
                    c.setdefault("id", r["id"])
                    sync_normalized_case_row(conn, c)
            except Exception:
                continue
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('live_board_normalized_v1','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
    test_routed_v2 = conn.execute("SELECT value FROM meta WHERE key='test_lane_routed_v2'").fetchone()
    if not (test_routed_v2 and test_routed_v2["value"] == "1"):
        import uuid
        from backend.core.app_time import utc_now
        from backend.core.test_case_ai import build_suspect_system_note_text
        from backend.core.test_case_rules import (
            TEST_LANE_STAGE,
            is_suspect_test_candidate,
            should_auto_move_to_test_lane,
        )

        active_rows = conn.execute(
            "SELECT id, data_json FROM cases WHERE status='reported' AND (closed_at IS NULL OR closed_at='') LIMIT 500"
        ).fetchall()
        moved_any = False
        now_mig = utc_now().isoformat(timespec="seconds")
        for r in active_rows:
            try:
                c = json.loads(r["data_json"])
                if not isinstance(c, dict):
                    continue
                c.setdefault("id", r["id"])
                stage_now = str(c.get("board_stage") or "")
                changed = False
                human_stage_test = any(
                    isinstance(h, dict)
                    and h.get("action") == "stage"
                    and h.get("to") == TEST_LANE_STAGE
                    and str(h.get("author") or "") != "Auto-Sort"
                    for h in (c.get("workspace_history") or [])
                )
                if (
                    stage_now == TEST_LANE_STAGE
                    and not should_auto_move_to_test_lane(c)
                    and not bool(c.get("is_test") or c.get("is_testing"))
                    and not human_stage_test
                ):
                    c["board_stage"] = ""
                    stage_now = ""
                    changed = True
                if not stage_now and not c.get("test_lane_overridden") and should_auto_move_to_test_lane(c):
                    c["board_stage"] = TEST_LANE_STAGE
                    changed = True
                elif not stage_now:
                    suspect, reason = is_suspect_test_candidate(c)
                    notes = c.setdefault("workspace_notes", [])
                    has_sys_note = any(
                        isinstance(n, dict) and not n.get("deleted_at") and n.get("kind") == "test_suspect"
                        for n in notes
                    )
                    if suspect and not has_sys_note:
                        notes.append({
                            "id": f"sys-test-{uuid.uuid4().hex[:12]}",
                            "text": build_suspect_system_note_text(reason, ai_verified=False),
                            "author": "System",
                            "author_id": "system",
                            "author_role": "system",
                            "system": True,
                            "kind": "test_suspect",
                            "created_at": now_mig,
                            "reply_to_id": None,
                            "file_ids": [],
                            "mentions": [],
                            "pinned": False,
                        })
                        changed = True
                if changed:
                    conn.execute(
                        "UPDATE cases SET data_json=? WHERE id=?",
                        (json.dumps(c, ensure_ascii=False, separators=(",", ":"), default=str), r["id"]),
                    )
                    sync_normalized_case_row(conn, c)
                    moved_any = True
            except Exception:
                continue
        if moved_any:
            bump_version(conn, "cases_version")
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('test_lane_routed_v1','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('test_lane_routed_v2','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
    schema = conn.execute("SELECT value FROM meta WHERE key='live_board_schema_version'").fetchone()
    if not schema or schema["value"] not in ("5", "6"):
        _migrate_proofs_to_invoices(conn, bump_version=bump_version)
    # Additive V2 indexes. Do not repeat the v5 content migration.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cases_history_cursor ON cases(opened_at DESC, id DESC)")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_cases_active_reported_cursor
                    ON cases(COALESCE(reported_at, opened_at) DESC, id DESC)
                    WHERE status='reported' AND (closed_at IS NULL OR closed_at='')""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_case_notes_cursor ON case_notes(case_id, created_at DESC, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_case_files_category_cursor ON case_attachments(case_id, category, created_at DESC, id DESC)")
    conn.execute(
        "INSERT INTO meta(key,value) VALUES('live_board_schema_version',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_LIVE_BOARD_SCHEMA_VERSION,),
    )
