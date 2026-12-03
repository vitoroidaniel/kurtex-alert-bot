"""Active alert persistence."""
from __future__ import annotations
import json
from datetime import datetime
from backend.storage import db
from backend.database.transactions import repository_cursor


def register_alerts(_storage_dir, now_iso):
    def _serialize_alert_record(record: dict) -> dict:
        r = dict(record)
        if isinstance(r.get("created_at"), datetime):
            r["created_at"] = r["created_at"].isoformat()
        if isinstance(r.get("last_escalated_at"), datetime):
            r["last_escalated_at"] = r["last_escalated_at"].isoformat()
        return r


    def upsert_active_alert(alert_id: str, record: dict) -> None:
        rec = _serialize_alert_record(record)
        tb = rec.get("taken_by")
        tb_id = int(tb[0]) if isinstance(tb, (list, tuple)) and tb else None
        with repository_cursor(db, _storage_dir(), write=True) as conn:
            conn.execute(
                """INSERT INTO active_alerts(alert_id, created_at, taken_by_id, data_json, updated_at)
                   VALUES(%s,%s,%s,%s,%s)
                   ON CONFLICT(alert_id) DO UPDATE SET
                       created_at=excluded.created_at,
                       taken_by_id=excluded.taken_by_id,
                       data_json=excluded.data_json,
                       updated_at=excluded.updated_at""",
                (
                    str(alert_id),
                    str(rec.get("created_at") or ""),
                    tb_id,
                    json.dumps(rec, separators=(",", ":"), default=str),
                    now_iso(),
                ),
            )


    def delete_active_alert(alert_id: str) -> None:
        with repository_cursor(db, _storage_dir(), write=True) as conn:
            conn.execute("DELETE FROM active_alerts WHERE alert_id=%s", (str(alert_id),))


    def save_active_alerts(alerts: dict) -> None:
        now = now_iso()
        with repository_cursor(db, _storage_dir(), write=True) as conn:
            conn.execute("DELETE FROM active_alerts")
            for aid, record in alerts.items():
                rec = _serialize_alert_record(record)
                tb = rec.get("taken_by")
                tb_id = int(tb[0]) if isinstance(tb, (list, tuple)) and tb else None
                conn.execute(
                    """INSERT INTO active_alerts(alert_id, created_at, taken_by_id, data_json, updated_at)
                       VALUES(%s,%s,%s,%s,%s)""",
                    (
                        str(aid),
                        str(rec.get("created_at") or ""),
                        tb_id,
                        json.dumps(rec, separators=(",", ":"), default=str),
                        now,
                    ),
                )


    def load_active_alerts() -> dict:
        """Load persisted open/non-done alerts in one indexed JOIN (zero O(K*N) loops)."""
        with repository_cursor(db, _storage_dir()) as conn:
            rows = conn.execute(
                """SELECT a.alert_id, a.data_json
                   FROM active_alerts a
                   LEFT JOIN cases c ON c.id = a.alert_id
                   WHERE c.status IS NULL OR c.status != 'done'""",
            ).fetchall()
        return {r["alert_id"]: json.loads(r["data_json"]) for r in rows}


    def prune_done_active_alerts() -> int:
        with repository_cursor(db, _storage_dir(), write=True) as conn:
            cur = conn.execute(
                "DELETE FROM active_alerts WHERE alert_id IN (SELECT id FROM cases WHERE status='done')"
            )
            return cur.rowcount


    # ── Async wrappers ────────────────────────────────────────────────────────────

    return (_serialize_alert_record, upsert_active_alert, delete_active_alert, save_active_alerts, load_active_alerts, prune_done_active_alerts)
