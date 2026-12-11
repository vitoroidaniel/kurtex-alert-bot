"""Native team administration. Identity changes and credential revocation are atomic."""
import json
import re
from datetime import datetime, timezone
from psycopg import sql
from backend.infrastructure.postgres_roster import ROLES, PROFILE_KEYS
from backend.infrastructure.postgres_case_persistence import CasePersistence
from backend.infrastructure.postgres_case_expenses import encoded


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
        self.persistence=CasePersistence("kurtex_domain_"+suffix,roster.schema)
        self.notes=sql.Identifier("kurtex_domain_"+suffix,"case_notes")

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

    def _sync_names(self,conn,uid,name,username,actor_id,actor_name):
        # Select using the indexed agent projection and normalized author IDs.
        # Also cover historical raw notes that have no normalized projection.
        rows=conn.execute(sql.SQL("""
            SELECT c.id,c.data_json FROM {} c
            WHERE (c.agent_id=%s AND c.status IN ('open','assigned','reported'))
               OR EXISTS (SELECT 1 FROM {} n WHERE n.case_id=c.id AND n.author_id=%s)
               OR EXISTS (
                    SELECT 1 FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(c.data_json::jsonb -> 'workspace_notes')='array'
                             THEN c.data_json::jsonb -> 'workspace_notes' ELSE '[]'::jsonb END
                    ) note WHERE note->>'author_id'=%s
               )
            ORDER BY c.id FOR UPDATE OF c
        """).format(self.persistence.cases,self.notes),(uid,str(uid),str(uid))).fetchall()
        changed=0
        stamp=datetime.now(timezone.utc).isoformat()
        for row in rows:
            case=json.loads(row["data_json"])
            if str(case.get("id"))!=row["id"]:raise ValueError("Case identity mismatch.")
            dirty=False
            if str(case.get("agent_id") or "")==str(uid) and case.get("status") in ("open","assigned","reported"):
                if case.get("agent_name")!=name or case.get("agent_username","")!=username:
                    case.update(agent_name=name,agent_username=username)
                    dirty=True
            for note in case.get("workspace_notes") or []:
                if isinstance(note,dict) and str(note.get("author_id") or "").strip()==str(uid) and note.get("author")!=name:
                    note["author"]=name
                    dirty=True
            if dirty:
                case["updated_at"]=stamp
                conn.execute(sql.SQL("UPDATE {} SET data_json=%s,updated_at=%s WHERE id=%s").format(self.persistence.cases),
                             (encoded(case),stamp,row["id"]))
                self.persistence.append_event(conn,case,"updated",actor_id,actor_name)
                changed+=1
        conn.execute(sql.SQL("UPDATE {} SET author_name=%s WHERE author_id=%s AND author_name IS DISTINCT FROM %s").format(self.notes),
                     (name,str(uid),name))
        return changed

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
            synced=0
            if old and data.get("sync_case_names",True) is True and (old["name"]!=name or old["username"]!=username):
                synced=self._sync_names(conn,uid,name,username,actor_id,operator["name"])
            self.roster._bump(conn,"users_version")
            return {"ok":True,"id":uid,"synced_cases":synced}
