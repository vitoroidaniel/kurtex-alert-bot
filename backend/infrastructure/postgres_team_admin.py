"""Native team administration. Identity changes and credential revocation are atomic."""
import json
import re
from datetime import datetime, timezone
from psycopg import sql
from backend.infrastructure.postgres_roster import ROLES, PROFILE_KEYS


class PostgresTeamAdmin:
    def __init__(self, roster, security, tokens):
        self.roster=roster
        self.pg=roster.pg
        if security.pg is not self.pg or tokens.pg is not self.pg:
            raise ValueError("Team repositories must share one transaction provider")
        suffix=roster.schema.removeprefix("kurtex_core_")
        if tokens.schema!="kurtex_aux_"+suffix or security.sessions.as_string().split(".")[0].strip('"')!="kurtex_security_"+suffix:
            raise ValueError("Team repositories must share one import")
        self.security=security
        self.tokens=tokens

    @staticmethod
    def identity(raw):
        value=str(raw or "").strip()
        if not re.fullmatch(r"[0-9]{1,19}",value) or not 0<int(value)<2**63:
            raise ValueError("Enter a valid Telegram user ID.")
        return int(value)

    def _revoke(self,conn,uid):
        conn.execute(sql.SQL("UPDATE {} SET revoked=1 WHERE uid=%s AND revoked=0").format(self.security.sessions),(uid,))
        for table,col in ((self.tokens.grants,"uid"),(self.tokens.codes,"uid"),(self.tokens.mobile_tokens,"user_id")):
            conn.execute(sql.SQL("DELETE FROM {} WHERE {}=%s").format(table,sql.Identifier(col)),(uid,))

    def change(self,actor,method,uid,data):
        if not isinstance(data,dict):
            raise ValueError("Invalid user payload.")
        uid=self.identity(uid)
        actor_id=self.identity(actor["id"])
        with self.pg.transaction() as conn:
            self.roster._lock(conn)
            def get(ident):
                return conn.execute(sql.SQL("SELECT * FROM {} WHERE id=%s FOR UPDATE").format(self.roster.users),(ident,)).fetchone()
            operator=get(actor_id)
            if not operator or operator["role"] not in ("developer","super_admin","manager","admin"):
                raise PermissionError("Manager access required.")
            dev=operator["role"]=="developer"
            old=get(uid)
            if method=="DELETE":
                if uid==actor_id:raise ValueError("You cannot remove your own access while signed in.")
                if not old:raise LookupError("User not found.")
                if old["role"]=="developer" and not dev:raise PermissionError("Only developers can remove developer accounts.")
                self._revoke(conn,uid)
                conn.execute(sql.SQL("DELETE FROM {} WHERE user_id=%s").format(self.roster.assignments),(uid,))
                conn.execute(sql.SQL("DELETE FROM {} WHERE id=%s").format(self.roster.users),(uid,))
                self.roster._bump(conn,"users_version")
                self.roster._bump(conn,"shifts_version")
                return {"ok":True}
            if method=="POST" and old:
                # Creation must never overwrite an existing account or role.
                raise ValueError("User already exists. Edit the existing account instead.")
            if method=="PATCH" and not dev:raise PermissionError("Only developers can edit user accounts.")
            if method=="PATCH" and not old:raise LookupError("User not found.")
            if method not in ("POST","PATCH"):raise ValueError("Invalid user operation.")
            if data.get("new_id") not in (None,"") and self.identity(data["new_id"])!=uid:
                raise ValueError("Telegram ID remapping requires a verified cross-domain identity migration.")
            name=str(data.get("name",(old or {}).get("name","")) or "").strip()
            username=str(data.get("username",(old or {}).get("username","")) or "").strip().lstrip("@")
            role=str(data.get("role",(old or {}).get("role","agent")) or "").strip()
            if not name or len(name)>120 or len(username)>64:raise ValueError("Enter a valid name and username.")
            if role not in ROLES:raise ValueError("Invalid role.")
            if role=="developer" and not dev:raise PermissionError("Only developers can assign developer access.")
            if uid==actor_id and old and old["role"]!=role:raise ValueError("You cannot change your own admin role while signed in.")
            extra=json.loads(old["extra_json"] or "{}") if old else {}
            if not isinstance(extra,dict):raise ValueError("Malformed user profile.")
            for key in PROFILE_KEYS:
                if key in data:
                    value=str(data[key] or "").strip()[:300 if key=="notes" else 120]
                    if value:extra[key]=value
                    else:extra.pop(key,None)
            stamp=datetime.now(timezone.utc).isoformat()
            if old:
                if old["role"]!=role:self._revoke(conn,uid)
                conn.execute(sql.SQL("UPDATE {} SET name=%s,username=%s,role=%s,extra_json=%s,updated_at=%s WHERE id=%s").format(self.roster.users),
                             (name,username,role,json.dumps(extra,ensure_ascii=False),stamp,uid))
            else:
                # Remove stale credentials left by any historical account removal.
                self._revoke(conn,uid)
                conn.execute(sql.SQL("INSERT INTO {} (id,name,username,role,extra_json,updated_at) VALUES(%s,%s,%s,%s,%s,%s)").format(self.roster.users),
                             (uid,name,username,role,json.dumps(extra,ensure_ascii=False),stamp))
            self.roster._bump(conn,"users_version")
            return {"ok":True,"id":uid,"synced_cases":0}
