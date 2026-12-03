"""Historical JSON imports, used only in explicit legacy recovery mode."""
from __future__ import annotations
import json
import logging
import sqlite3
from pathlib import Path
from backend.database.repositories.case_writes import extract_case_columns as _extract_case_columns

logger = logging.getLogger(__name__)

def _migrate_legacy_json(conn: sqlite3.Connection, data_dir: Path, *, bump_version) -> None:
    def _done(flag: str) -> bool:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (flag,)).fetchone()
        return bool(row and row["value"] == "1")

    def _mark(flag: str) -> None:
        conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (flag, "1"),
        )

    def _run_step(flag: str, filenames: tuple[str, ...], importer) -> None:
        if _done(flag):
            return
        for fname in filenames:
            src = data_dir / fname
            if not src.exists():
                continue
            try:
                raw = json.loads(src.read_text(encoding="utf-8"))
                importer(raw, src)
                # Mark done only after clean parse + import so partial/corrupt files retry.
                _mark(flag)
            except Exception as exc:
                logger.warning("Could not migrate legacy %s (will retry next init): %s", fname, exc)
            return
        # No legacy JSON exists on disk; mark complete.
        _mark(flag)

    def _import_cases(rows, cases_file: Path) -> None:
        if not isinstance(rows, list):
            raise ValueError("cases.json root must be a list")
        for c in rows:
            if isinstance(c, dict) and c.get("id"):
                conn.execute(
                    """INSERT OR IGNORE INTO cases(
                        id, status, agent_id, opened_at, assigned_at, reported_at,
                        closed_at, updated_at, report_msg_id, unit_number,
                        driver_name, group_name, source, workspace_request_id,
                        created_by_id, data_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    _extract_case_columns(c),
                )
        logger.info("Migrated %d legacy case(s) from %s", len(rows), cases_file)

    def _import_users(raw, users_file: Path) -> None:
        if not isinstance(raw, dict):
            raise ValueError("users.json root must be a dict")
        for uid_str, u in raw.items():
            if not isinstance(u, dict):
                continue
            try:
                uid = int(uid_str)
            except (TypeError, ValueError):
                continue
            extra = {k: v for k, v in u.items() if k not in ("name", "username", "role")}
            conn.execute(
                """INSERT OR IGNORE INTO users(id, name, username, role, extra_json, updated_at)
                   VALUES(?,?,?,?,?,?)""",
                (
                    uid,
                    str(u.get("name") or ""),
                    str(u.get("username") or "").lstrip("@"),
                    str(u.get("role") or "agent"),
                    json.dumps(extra, separators=(",", ":"), default=str),
                    "",
                ),
            )
        logger.info("Migrated %d legacy user(s) from %s", len(raw), users_file)

    def _import_alerts(raw, _alerts_file: Path) -> None:
        if not isinstance(raw, dict):
            raise ValueError("active_alerts.json root must be a dict")
        for aid, rec in raw.items():
            if not isinstance(rec, dict):
                continue
            tb = rec.get("taken_by")
            tb_id = int(tb[0]) if isinstance(tb, (list, tuple)) and tb else None
            conn.execute(
                """INSERT OR IGNORE INTO active_alerts(alert_id, created_at, taken_by_id, data_json, updated_at)
                   VALUES(?,?,?,?,?)""",
                (
                    str(aid),
                    str(rec.get("created_at") or ""),
                    tb_id,
                    json.dumps(rec, separators=(",", ":"), default=str),
                    "",
                ),
            )
        logger.info("Migrated %d legacy active alert(s)", len(raw))

    def _import_prefs(raw, pfile: Path) -> None:
        if not isinstance(raw, dict):
            raise ValueError(f"{pfile.name} root must be a dict")
        for uid_str, val in raw.items():
            if isinstance(val, dict):
                conn.execute(
                    "INSERT OR IGNORE INTO preferences(user_id, data_json, updated_at) VALUES(?,?,?)",
                    (str(uid_str), json.dumps(val, ensure_ascii=False, separators=(",", ":")), ""),
                )
        logger.info("Migrated preferences from %s", pfile)

    def _import_perms(raw, _perms_file: Path) -> None:
        if not isinstance(raw, dict):
            raise ValueError("role_permissions.json root must be a dict")
        for role, pages in raw.items():
            if isinstance(pages, list):
                conn.execute(
                    "INSERT OR IGNORE INTO role_permissions(role, pages_json) VALUES(?,?)",
                    (str(role), json.dumps(pages)),
                )

    def _import_notifs(raw, _nfile: Path) -> None:
        if not isinstance(raw, list):
            raise ValueError("notifications.json root must be a list")
        for item in raw[-1000:]:
            if isinstance(item, dict) and item.get("id"):
                conn.execute(
                    """INSERT OR IGNORE INTO notifications(id, user_key, created_at, seen, data_json)
                       VALUES(?,?,?,?,?)""",
                    (
                        str(item["id"]),
                        str(item.get("user") or "user"),
                        str(item.get("created_at") or ""),
                        1 if item.get("seen") else 0,
                        json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                    ),
                )

    def _import_order(raw, _ofile: Path) -> None:
        if isinstance(raw, dict) and isinstance(raw.get("groups"), dict):
            conn.execute(
                "INSERT OR IGNORE INTO kv_state(key, version, data_json) VALUES(?,?,?)",
                (
                    "workspace_card_order",
                    int(raw.get("version") or 0),
                    json.dumps(raw.get("groups") or {}, separators=(",", ":")),
                ),
            )

    _run_step("migrated_cases", ("cases.json",), _import_cases)
    _run_step("migrated_users", ("users.json",), _import_users)
    _run_step("migrated_alerts", ("active_alerts.json",), _import_alerts)
    _run_step("migrated_prefs", ("dashboard_preferences.json", "frontend_preferences.json"), _import_prefs)
    _run_step("migrated_perms", ("role_permissions.json",), _import_perms)
    _run_step("migrated_notifs", ("dashboard_notifications.json", "notifications.json"), _import_notifs)
    _run_step("migrated_order", ("workspace_card_order.json",), _import_order)

    for ver_key in ("cases_version", "users_version", "shifts_version", "feedback_version"):
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?, '1')", (ver_key,))
