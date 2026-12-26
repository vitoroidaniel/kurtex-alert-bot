"""PostgreSQL active-alert persistence shared by Telegram and the API.

A case row is locked before changing its alert when it exists. This prevents
recreating an active alert after a concurrent case closure. There is no local
JSON snapshot or whole-table overwrite method.
"""
import json
import re
from datetime import datetime,timezone
from psycopg import sql


class PostgresActiveAlerts:
    def __init__(self,pg,import_id):
        if not re.fullmatch(r"[a-f0-9]{32}",import_id):
            raise ValueError("Verified native import ID required")
        self.pg=pg
        self.alerts=sql.Identifier("kurtex_core_"+import_id,"active_alerts")
        self.cases=sql.Identifier("kurtex_domain_"+import_id,"cases")

    def upsert_active_alert(self,alert_id,record):
        with self.pg.transaction() as conn:
            case=conn.execute(sql.SQL("SELECT status FROM {} WHERE id=%s FOR UPDATE").format(self.cases),(alert_id,)).fetchone()
            if case and case["status"]=="done":
                return False
            return self._store(conn,alert_id,record)

    def save_unassigned_alert_delivery(self,alert_id,record):
        with self.pg.transaction() as conn:
            row=conn.execute(sql.SQL("SELECT status,agent_id FROM {} WHERE id=%s FOR UPDATE")
                             .format(self.cases),(alert_id,)).fetchone()
            if not row or row["status"] not in ("open","missed") or row["agent_id"] is not None:
                return False
            return self._store(conn,alert_id,record)

    def _store(self,conn,alert_id,record):
        if not isinstance(alert_id,str) or not alert_id or not isinstance(record,dict):
            raise ValueError("Invalid alert")
        rec=dict(record)
        for key in ("created_at","last_escalated_at"):
            if isinstance(rec.get(key),datetime):
                rec[key]=rec[key].isoformat()
        taken=rec.get("taken_by")
        taken_id=int(taken[0]) if isinstance(taken,(list,tuple)) and taken else None
        conn.execute(sql.SQL("INSERT INTO {} (alert_id,created_at,taken_by_id,data_json,updated_at) "
                             "VALUES(%s,%s,%s,%s,%s) ON CONFLICT(alert_id) DO UPDATE SET "
                             "created_at=excluded.created_at,taken_by_id=excluded.taken_by_id,"
                             "data_json=excluded.data_json,updated_at=excluded.updated_at").format(self.alerts),
                     (alert_id,str(rec.get("created_at") or ""),taken_id,
                      json.dumps(rec,separators=(",",":"),default=str),datetime.now(timezone.utc).isoformat()))
        return True

    def delete_active_alert(self,alert_id):
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE alert_id=%s").format(self.alerts),(str(alert_id),))

    def load_active_alerts(self):
        with self.pg.transaction(read_only=True) as conn:
            rows=conn.execute(sql.SQL("SELECT a.alert_id,a.data_json FROM {} a LEFT JOIN {} c "
                                      "ON c.id=a.alert_id WHERE c.status IS NULL OR c.status!='done'")
                              .format(self.alerts,self.cases)).fetchall()
            return {r["alert_id"]:json.loads(r["data_json"]) for r in rows}

    def prune_done_active_alerts(self):
        with self.pg.transaction() as conn:
            return conn.execute(sql.SQL("DELETE FROM {} a USING {} c WHERE a.alert_id=c.id AND c.status='done'")
                                .format(self.alerts,self.cases)).rowcount
