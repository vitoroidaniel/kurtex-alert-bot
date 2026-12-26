"""Account-scoped PostgreSQL preferences and notifications on shadow schemas.

HTTP authorization and validated preference payloads remain the caller's
responsibility. Shared team views and session management are separate domains.
"""
import json
import re
from datetime import datetime, timezone

from psycopg import sql
from backend.infrastructure.postgres_case_expenses import encoded


class PostgresAccountState:
    SECTION_TYPES = {"overview": dict, "home_grid": dict, "home_notes": list,
                     "interface": dict, "quick_replies": (list, type(None)),
                     "case_reads": dict}

    def __init__(self, pg, schema):
        if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}", schema):
            raise ValueError("Only isolated core rehearsal schemas are supported")
        self.pg = pg
        self.preferences = sql.Identifier(schema, "preferences")
        self.notifications = sql.Identifier(schema, "notifications")

    @staticmethod
    def _uid(user_id):
        if user_id is None or isinstance(user_id, bool):
            raise ValueError("Authenticated account required")
        uid = str(user_id).strip()
        if not uid or len(uid) > 160:
            raise ValueError("Invalid account identifier")
        return uid

    @staticmethod
    def _decode(raw):
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Malformed stored account state")
        return data

    def get_preferences(self, user_id):
        uid = self._uid(user_id)
        with self.pg.transaction(read_only=True) as conn:
            row = conn.execute(sql.SQL("SELECT data_json FROM {} WHERE user_id=%s")
                               .format(self.preferences), (uid,)).fetchone()
            return self._decode(row["data_json"]) if row else {}

    def save_section(self, user_id, section, value):
        uid = self._uid(user_id)
        if section not in self.SECTION_TYPES or not isinstance(value, self.SECTION_TYPES[section]):
            raise ValueError("Unsupported preference section or value")
        stamp = datetime.now(timezone.utc).isoformat()
        with self.pg.transaction() as conn:
            # Establish the row first, including concurrent first-time writers.
            conn.execute(sql.SQL("INSERT INTO {} (user_id,data_json,updated_at) VALUES(%s,%s,%s) "
                                 "ON CONFLICT(user_id) DO NOTHING").format(self.preferences),
                         (uid, "{}", stamp))
            row = conn.execute(sql.SQL("SELECT data_json FROM {} WHERE user_id=%s FOR UPDATE")
                               .format(self.preferences), (uid,)).fetchone()
            data = self._decode(row["data_json"])
            if section == "interface":
                existing = data.get(section)
                value = {**(existing if isinstance(existing, dict) else {}), **value}
            elif section == "case_reads":
                existing = data.get(section)
                merged = {str(k): v for k, v in (existing.items() if isinstance(existing, dict) else ())
                          if k and isinstance(v, str)}
                for cid, ts in value.items():
                    key, val = str(cid or "").strip(), str(ts or "").strip()
                    if key and val and val > merged.get(key, ""):
                        merged[key] = val
                value = dict(sorted(merged.items(), key=lambda item: item[1], reverse=True)[:600])
            data[section] = value
            conn.execute(sql.SQL("UPDATE {} SET data_json=%s,updated_at=%s WHERE user_id=%s")
                         .format(self.preferences), (encoded(data), stamp, uid))
            return value

    def list_notifications(self, user_id, *, include_restricted=False):
        uid = self._uid(user_id)
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(sql.SQL("SELECT data_json FROM {} WHERE user_key=%s "
                                        "ORDER BY created_at DESC LIMIT 200").format(self.notifications),
                                (uid,)).fetchall()
        items = [self._decode(row["data_json"]) for row in rows]
        if not include_restricted:
            items = [n for n in items if n.get("kind") not in ("ai", "system", "developer")]
        return {"items": items[:100], "unseen": sum(1 for n in items if not n.get("seen"))}

    def mark_seen(self, user_id, notification_id=None):
        uid = self._uid(user_id)
        if notification_id is not None and (not isinstance(notification_id, str) or not notification_id):
            raise ValueError("Invalid notification ID")
        with self.pg.transaction() as conn:
            where = sql.SQL("user_key=%s AND seen=0")
            args = [uid]
            if notification_id is not None:
                where += sql.SQL(" AND id=%s")
                args.append(notification_id)
            rows = conn.execute(sql.SQL("SELECT id,data_json FROM {} WHERE {} ORDER BY id FOR UPDATE")
                                .format(self.notifications, where), args).fetchall()
            for row in rows:
                item = self._decode(row["data_json"])
                item["seen"] = True
                conn.execute(sql.SQL("UPDATE {} SET seen=1,data_json=%s WHERE id=%s AND user_key=%s")
                             .format(self.notifications), (encoded(item), row["id"], uid))
            return {"ok": True}

    def get_overview(self,user_id):
        value=self.get_preferences(user_id).get("overview")
        return value if isinstance(value,self.SECTION_TYPES["overview"]) else {}

    def save_overview(self,user_id,value):
        return self.save_section(user_id,"overview",value)

    def get_interface(self,user_id):
        value=self.get_preferences(user_id).get("interface")
        return value if isinstance(value,self.SECTION_TYPES["interface"]) else {}

    def save_interface(self,user_id,value):
        return self.save_section(user_id,"interface",value)

    def get_home_grid(self,user_id):
        value=self.get_preferences(user_id).get("home_grid")
        return value if isinstance(value,self.SECTION_TYPES["home_grid"]) else {}

    def save_home_grid(self,user_id,value):
        return self.save_section(user_id,"home_grid",value)

    def get_home_notes(self,user_id):
        value=self.get_preferences(user_id).get("home_notes")
        return value if isinstance(value,self.SECTION_TYPES["home_notes"]) else []

    def save_home_notes(self,user_id,value):
        return self.save_section(user_id,"home_notes",value)

    def get_quick_replies(self,user_id,data_dir=None):
        value=self.get_preferences(user_id).get("quick_replies")
        return value if isinstance(value,self.SECTION_TYPES["quick_replies"]) else None

    def save_quick_replies(self,user_id,value,data_dir=None):
        return self.save_section(user_id,"quick_replies",value)

    def get_case_reads(self,user_id,data_dir=None):
        value=self.get_preferences(user_id).get("case_reads")
        return {str(k):v for k,v in value.items() if k and isinstance(v,str)} if isinstance(value,dict) else {}

    def save_case_reads(self,user_id,value,data_dir=None):
        return self.save_section(user_id,"case_reads",value)
