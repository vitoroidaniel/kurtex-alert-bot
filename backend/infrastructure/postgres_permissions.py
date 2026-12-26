"""Native role permissions and security events for a reconciled core schema."""
import json
import re
from datetime import datetime,timezone
from psycopg import sql
from backend.storage.security_events import ACTIONS

class PostgresPermissions:
    def __init__(self,pg,schema,defaults,pages):
        if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}",schema):
            raise ValueError("Verified core schema required")
        self.pg=pg
        self.schema=schema
        self.defaults={role:list(values) for role,values in defaults.items()}
        self.pages=tuple(pages)
        self.table=sql.Identifier(schema,"role_permissions")
        self.meta=sql.Identifier(schema,"meta")

    def _load(self,conn):
        data={role:list(values) for role,values in self.defaults.items()}
        rows=conn.execute(sql.SQL("SELECT role,pages_json FROM {}").format(self.table)).fetchall()
        for row in rows:
            role=row["role"]
            if role in ("agent","super_admin"):
                values=json.loads(row["pages_json"])
                if not isinstance(values,list) or any(not isinstance(v,str) for v in values):
                    raise ValueError("Invalid stored role permissions")
                data[role]=[v for v in values if v in self.pages or v=="my_profile"]
        if rows:
            for key,page in (("shifts_perm_seeded","shifts"),("bot_issues_perm_seeded","bot_issues"),("users_perm_seeded","users")):
                seeded=conn.execute(sql.SQL("SELECT value FROM {} WHERE key=%s").format(self.meta),(key,)).fetchone()
                if not seeded and page not in data["super_admin"]:
                    data["super_admin"].append(page)
        for role in data:
            for page in ("overview","my_profile","report_issue"):
                if page not in data[role]:
                    if page=="overview":
                        data[role].insert(0,page)
                    else:
                        data[role].append(page)
        return data

    def load(self):
        # Database failures propagate instead of silently granting default access.
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            return self._load(conn)

    def save(self,data,*,editable_roles=("agent","super_admin")):
        if not isinstance(data,dict) or not set(editable_roles)<={"agent","super_admin"}:
            raise ValueError("Invalid permission update")
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":role-permissions",))
            existing=self._load(conn)
            clean={}
            for role in ("agent","super_admin"):
                vals=data.get(role,existing[role]) if role in editable_roles else existing[role]
                if not isinstance(vals,list) or any(not isinstance(v,str) for v in vals):
                    raise ValueError("Invalid permission list")
                clean[role]=[p for p in self.pages if p in vals]
                if "overview" not in clean[role]:
                    clean[role].insert(0,"overview")
                conn.execute(sql.SQL("INSERT INTO {} (role,pages_json) VALUES(%s,%s) ON CONFLICT(role) DO UPDATE SET pages_json=excluded.pages_json")
                             .format(self.table),(role,json.dumps(clean[role])))
            for key in ("shifts_perm_seeded","bot_issues_perm_seeded","users_perm_seeded"):
                conn.execute(sql.SQL("INSERT INTO {} (key,value) VALUES(%s,'1') ON CONFLICT(key) DO UPDATE SET value='1'")
                             .format(self.meta),(key,))
            return clean

class PostgresSecurityAudit:
    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}",schema):
            raise ValueError("Verified core schema required")
        self.pg=pg
        self.table=sql.Identifier(schema,"security_events")

    def record(self,actor_id,action,outcome,case_id=""):
        if action not in ACTIONS or outcome not in ("success","failure","denied"):
            raise ValueError("Invalid security audit event")
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("INSERT INTO {} (created_at,actor_id,action,outcome,case_id) VALUES(%s,%s,%s,%s,%s)")
                         .format(self.table),(datetime.now(timezone.utc).isoformat(),str(actor_id)[:32],action,outcome,str(case_id)[:128]))

    def recent(self):
        with self.pg.transaction(read_only=True) as conn:
            return [dict(r) for r in conn.execute(sql.SQL("SELECT * FROM {} ORDER BY id DESC LIMIT 100").format(self.table))]
