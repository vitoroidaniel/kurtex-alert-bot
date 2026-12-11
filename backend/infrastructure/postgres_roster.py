"""PostgreSQL user and shift repository on a verified core schema.

All roster and shift mutations share a transaction-scoped advisory lock. No
implicit user creation, default shift seeding or SQLite fallback. The caller
must authorize administrative changes. Telegram ID remapping requires a separate
cross-domain identity migration and is explicitly refused here.
"""
import json
import re
import uuid
from datetime import datetime, timezone

from psycopg import sql
from backend.core.shift_rules import _validate_days, _validate_time, _validate_timezone, is_shift_active_at

ROLES = {"developer", "super_admin", "agent"}
PROFILE_KEYS = ("title", "phone", "email", "notes")


class PostgresRoster:
    def __init__(self, pg, schema):
        if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}", schema):
            raise ValueError("Only isolated core rehearsal schemas are supported")
        self.pg = pg
        self.schema = schema
        self.users = sql.Identifier(schema, "users")
        self.shifts = sql.Identifier(schema, "shifts")
        self.assignments = sql.Identifier(schema, "user_shifts")
        self.meta = sql.Identifier(schema, "meta")

    def _lock(self, conn):
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.schema + ":roster",))

    def _bump(self, conn, key):
        conn.execute(sql.SQL("INSERT INTO {} AS current_meta (key,value) VALUES(%s,'1') "
                             "ON CONFLICT(key) DO UPDATE SET value=(current_meta.value::bigint+1)::text")
                     .format(self.meta), (key,))

    @staticmethod
    def _user(row):
        extra = json.loads(row["extra_json"] or "{}")
        if not isinstance(extra, dict):
            raise ValueError("Malformed user profile")
        return {**extra, "name": row["name"], "username": row["username"], "role": row["role"]}

    def get_user(self, user_id):
        with self.pg.transaction(read_only=True) as conn:
            row = conn.execute(sql.SQL("SELECT * FROM {} WHERE id=%s").format(self.users), (int(user_id),)).fetchone()
            return self._user(row) if row else None

    def get_all_users(self):
        with self.pg.transaction(read_only=True) as conn:
            return {str(r["id"]):self._user(r) for r in conn.execute(sql.SQL("SELECT * FROM {}").format(self.users))}

    def get_all_user_dicts(self):
        return [{"id":int(uid), "name":u["name"], "username":u["username"], "role":u["role"],
                 **{k:u[k] for k in PROFILE_KEYS if u.get(k)}} for uid,u in self.get_all_users().items()]

    def has_role(self, user_id, *roles):
        user = self.get_user(user_id)
        return bool(user and user["role"] in roles)

    def is_authorized(self, user_id):
        return self.get_user(user_id) is not None

    def get_alert_recipients(self):
        return [int(uid) for uid,u in self.get_all_users().items() if u["role"] in ("agent","super_admin")]

    def add_user(self, user_id, name, username, role):
        if role not in ROLES:
            return False
        with self.pg.transaction() as conn:
            self._lock(conn)
            conn.execute(sql.SQL("INSERT INTO {} (id,name,username,role,extra_json,updated_at) VALUES(%s,%s,%s,%s,'{{}}',%s) "
                                 "ON CONFLICT(id) DO UPDATE SET name=excluded.name,username=excluded.username,role=excluded.role,updated_at=excluded.updated_at")
                         .format(self.users), (int(user_id),str(name),str(username or "").strip().lstrip("@"),role,datetime.now(timezone.utc).isoformat()))
            self._bump(conn,"users_version")
        return True

    def remove_user(self, user_id):
        uid = int(user_id)
        with self.pg.transaction() as conn:
            self._lock(conn)
            if conn.execute(sql.SQL("DELETE FROM {} WHERE id=%s").format(self.users),(uid,)).rowcount == 0:
                return False
            conn.execute(sql.SQL("DELETE FROM {} WHERE user_id=%s").format(self.assignments),(uid,))
            self._bump(conn,"users_version")
            self._bump(conn,"shifts_version")
        return True

    def edit_role(self, user_id, role):
        if role not in ROLES:
            return False
        with self.pg.transaction() as conn:
            self._lock(conn)
            changed=conn.execute(sql.SQL("UPDATE {} SET role=%s,updated_at=%s WHERE id=%s")
                                 .format(self.users),(role,datetime.now(timezone.utc).isoformat(),int(user_id))).rowcount
            if changed:
                self._bump(conn,"users_version")
            return bool(changed)

    def edit_user(self, user_id, name, username, role, *, new_user_id=None, extra=None):
        uid=int(user_id)
        if role not in ROLES:
            return False
        if new_user_id is not None and int(new_user_id)!=uid:
            raise ValueError("Telegram ID remapping requires verified cross-domain identity migration")
        with self.pg.transaction() as conn:
            self._lock(conn)
            row=conn.execute(sql.SQL("SELECT extra_json FROM {} WHERE id=%s FOR UPDATE").format(self.users),(uid,)).fetchone()
            if not row:
                return False
            data=json.loads(row["extra_json"] or "{}")
            if not isinstance(data,dict):
                raise ValueError("Malformed user profile")
            for key in PROFILE_KEYS:
                if isinstance(extra,dict) and key in extra:
                    val=str(extra[key] or "").strip()[:300 if key=="notes" else 120]
                    if val:
                        data[key]=val
                    else:
                        data.pop(key,None)
            conn.execute(sql.SQL("UPDATE {} SET name=%s,username=%s,role=%s,extra_json=%s,updated_at=%s WHERE id=%s")
                         .format(self.users),(str(name).strip(),str(username or "").strip().lstrip("@"),role,
                          json.dumps(data,ensure_ascii=False,separators=(",",":")),datetime.now(timezone.utc).isoformat(),uid))
            self._bump(conn,"users_version")
            return True

    def sync_telegram_username(self, user_id, username):
        clean=str(username or "").strip().lstrip("@")
        with self.pg.transaction() as conn:
            self._lock(conn)
            changed=conn.execute(sql.SQL("UPDATE {} SET username=%s,updated_at=%s WHERE id=%s AND username IS DISTINCT FROM %s")
                                 .format(self.users),(clean,datetime.now(timezone.utc).isoformat(),int(user_id),clean)).rowcount
            if changed:
                self._bump(conn,"users_version")
            return bool(changed)

    def _list_shifts(self,conn):
        assignments={}
        for row in conn.execute(sql.SQL("SELECT user_id,shift_id FROM {} ORDER BY user_id").format(self.assignments)):
            assignments.setdefault(row["shift_id"],[]).append(int(row["user_id"]))
        rows=conn.execute(sql.SQL("SELECT * FROM {} ORDER BY start_time,lower(name),id").format(self.shifts)).fetchall()
        return [{**{k:r[k] for k in ("id","name","start_time","end_time","created_at","updated_at")},
                 "days":json.loads(r["days_json"]),"timezone":r["timezone"] or "America/Chicago",
                 "enabled":bool(r["enabled"]),"user_ids":assignments.get(r["id"],[])} for r in rows]

    def list_shifts(self):
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            return self._list_shifts(conn)

    def get_shift(self, shift_id):
        return next((s for s in self.list_shifts() if s["id"]==shift_id),None)

    def _set_assignments(self,conn,shift_id,user_ids):
        if not isinstance(user_ids,list) or len(user_ids)>500:
            raise ValueError("Invalid shift user list.")
        if any(type(uid) not in (int,str) or not re.fullmatch(r"[0-9]{1,19}",str(uid)) or not 0<int(uid)<2**63 for uid in user_ids):
            raise ValueError("Invalid shift user ID.")
        ids=list(dict.fromkeys(int(uid) for uid in user_ids))
        valid=[]
        for uid in ids:
            if conn.execute(sql.SQL("SELECT 1 FROM {} WHERE id=%s").format(self.users),(uid,)).fetchone():
                valid.append(uid)
        if len(valid)!=len(ids):
            raise ValueError("Unknown shift user.")
        conn.execute(sql.SQL("DELETE FROM {} WHERE shift_id=%s").format(self.assignments),(shift_id,))
        with conn.cursor() as cur:
            cur.executemany(sql.SQL("INSERT INTO {} (user_id,shift_id) VALUES(%s,%s)").format(self.assignments),[(uid,shift_id) for uid in valid])

    def _save_shift(self,conn,ident,values,creating):
        name=str(values.get("name") or "").strip()[:60]
        if not name:
            raise ValueError("Shift name is required.")
        start=_validate_time(values.get("start_time"),"Start time")
        end=_validate_time(values.get("end_time"),"End time")
        if start==end:
            raise ValueError("Start time and end time cannot be identical.")
        days=json.dumps(_validate_days(values.get("days")))
        tz=_validate_timezone(values.get("timezone"))
        enabled=int(bool(values.get("enabled")))
        now=datetime.now(timezone.utc).isoformat()
        if creating:
            conn.execute(sql.SQL("INSERT INTO {} (id,name,start_time,end_time,days_json,timezone,enabled,created_at,updated_at) "
                                 "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)").format(self.shifts),(ident,name,start,end,days,tz,enabled,now,now))
        else:
            conn.execute(sql.SQL("UPDATE {} SET name=%s,start_time=%s,end_time=%s,days_json=%s,timezone=%s,enabled=%s,updated_at=%s WHERE id=%s")
                         .format(self.shifts),(name,start,end,days,tz,enabled,now,ident))
        if "user_ids" in values and values["user_ids"] is not None:
            self._set_assignments(conn,ident,values["user_ids"])
        self._bump(conn,"shifts_version")
        return next(s for s in self._list_shifts(conn) if s["id"]==ident)

    def create_shift(self, *, name,start_time,end_time,days,timezone="America/Chicago",enabled=True,user_ids=None):
        with self.pg.transaction() as conn:
            self._lock(conn)
            return self._save_shift(conn,str(uuid.uuid4())[:12],
                dict(name=name,start_time=start_time,end_time=end_time,days=days,timezone=timezone,enabled=enabled,user_ids=user_ids),True)

    def update_shift(self,shift_id,**updates):
        with self.pg.transaction() as conn:
            self._lock(conn)
            existing=next((s for s in self._list_shifts(conn) if s["id"]==shift_id),None)
            if not existing:
                raise LookupError("Shift not found.")
            values={**existing,**{k:v for k,v in updates.items() if v is not None}}
            if updates.get("user_ids") is None:
                values.pop("user_ids",None)
            return self._save_shift(conn,shift_id,values,False)

    def delete_shift(self,shift_id):
        with self.pg.transaction() as conn:
            self._lock(conn)
            conn.execute(sql.SQL("DELETE FROM {} WHERE shift_id=%s").format(self.assignments),(shift_id,))
            changed=conn.execute(sql.SQL("DELETE FROM {} WHERE id=%s").format(self.shifts),(shift_id,)).rowcount
            if changed:
                self._bump(conn,"shifts_version")
            return bool(changed)

    def set_user_shifts(self,user_id,shift_ids):
        uid=int(user_id)
        cleaned=list(dict.fromkeys(str(s).strip() for s in shift_ids or []))
        with self.pg.transaction() as conn:
            self._lock(conn)
            if not conn.execute(sql.SQL("SELECT 1 FROM {} WHERE id=%s").format(self.users),(uid,)).fetchone():
                raise LookupError("User not found.")
            valid={r["id"] for r in conn.execute(sql.SQL("SELECT id FROM {}").format(self.shifts))}
            if set(cleaned)-valid:
                raise ValueError("Unknown shift")
            conn.execute(sql.SQL("DELETE FROM {} WHERE user_id=%s").format(self.assignments),(uid,))
            with conn.cursor() as cur:
                cur.executemany(sql.SQL("INSERT INTO {} (user_id,shift_id) VALUES(%s,%s)").format(self.assignments),[(uid,s) for s in cleaned])
            self._bump(conn,"shifts_version")
            return cleaned

    def get_on_shift_state(self,now_utc=None):
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            shifts=self._list_shifts(conn)
            users={int(r["id"]):dict(self._user(r),id=int(r["id"])) for r in
                   conn.execute(sql.SQL("SELECT * FROM {} WHERE role IN ('agent','super_admin')").format(self.users))}
        active=[s for s in shifts if is_shift_active_at(s,now_utc)]
        ids={uid for s in active for uid in s["user_ids"] if uid in users}
        on_duty=sorted((users[uid] for uid in ids),key=lambda u:((u.get("name") or "").casefold(),u["id"]))
        return {"shifts":shifts,"active_shifts":active,"on_duty_users":on_duty,
                "on_duty_user_ids":[u["id"] for u in on_duty],
                "has_configured_shifts":any(s["enabled"] for s in shifts),"using_fallback":not on_duty}
