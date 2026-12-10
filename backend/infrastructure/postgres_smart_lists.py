"""Native Smart Lists repository on verified PostgreSQL sheet schemas.

All writes lock the parent list before changing entries or list metadata.
Caller must enforce page/role authorization. No default lists are seeded.
"""
import json
import re
import secrets
from datetime import datetime, timezone

from psycopg import sql
from backend.storage.smart_lists_store import DEFAULTS, _validate_values


def stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class PostgresSmartLists:
    def __init__(self, pg, schema):
        if not re.fullmatch(r"kurtex_sheets_[a-f0-9]{32}", schema):
            raise ValueError("Only isolated sheets rehearsal schemas are supported")
        self.pg = pg
        self.lists = sql.Identifier(schema, "lists")
        self.entries = sql.Identifier(schema, "entries")
        self.appearance = sql.Identifier(schema, "list_appearance")
        self.audit = sql.Identifier(schema, "entry_audit")
        self.order_sequence = sql.Identifier(schema, "smart_list_order_seq")
        self.audit_sequence = sql.Identifier(schema, "smart_list_audit_seq")

    def _next(self, conn, seq):
        return conn.execute("SELECT nextval(%s::regclass) AS id", (seq.as_string(conn),)).fetchone()["id"]

    def _locked_list(self, conn, list_id):
        return conn.execute(sql.SQL("SELECT * FROM {} WHERE id=%s AND archived=0 FOR UPDATE")
                            .format(self.lists), (list_id,)).fetchone()

    def _audit(self, conn, list_id, actor, action, values, entry_id=None):
        conn.execute(sql.SQL("INSERT INTO {} (id,entry_id,list_id,actor,action,values_json,created_at) "
                             "VALUES(%s,%s,%s,%s,%s,%s,%s)").format(self.audit),
                     (self._next(conn, self.audit_sequence), entry_id, list_id, str(actor),
                      action, json.dumps(values), stamp()))

    def list_all(self):
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(sql.SQL(
                "SELECT l.*,COALESCE(a.color,'default') AS color,"
                "(SELECT COUNT(*) FROM {} e WHERE e.list_id=l.id) AS count "
                "FROM {} l LEFT JOIN {} a ON a.list_id=l.id "
                "WHERE l.archived=0 ORDER BY l.source_order,l.id"
            ).format(self.entries, self.lists, self.appearance)).fetchall()
        return [{"id": r["id"], "name": r["name"], "fields": json.loads(r["fields"]),
                 "count": r["count"], "color": r["color"]} for r in rows]

    def get_list_with_entries(self, list_id):
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            row = conn.execute(sql.SQL("SELECT l.*,COALESCE(a.color,'default') AS color FROM {} l "
                                      "LEFT JOIN {} a ON a.list_id=l.id WHERE l.id=%s AND l.archived=0")
                               .format(self.lists, self.appearance), (list_id,)).fetchone()
            if not row:
                return None, []
            entries = conn.execute(sql.SQL("SELECT * FROM {} WHERE list_id=%s ORDER BY updated_at DESC,id DESC")
                                    .format(self.entries), (list_id,)).fetchall()
            return ({"id": row["id"], "name": row["name"], "fields": json.loads(row["fields"]),
                     "count": len(entries), "color": row["color"]},
                    [{"id": e["id"], "values": json.loads(e["values_json"]),
                      "updated_at": e["updated_at"]} for e in entries])

    def create_list(self, name, fields, user_id):
        if not isinstance(name, str) or not name.strip() or not isinstance(fields, list) or not 1 <= len(fields) <= 25:
            raise ValueError("Name and 1-25 fields required")
        valid = []
        for i, f in enumerate(fields):
            if not isinstance(f, dict):
                raise ValueError("Invalid field")
            typ, label = f.get("type"), str(f.get("label", "")).strip()[:60]
            if typ not in ("text", "number", "date", "select", "checkbox") or not label:
                raise ValueError("Invalid field type or label")
            opts = [str(v)[:80] for v in f.get("options", [])[:40]] if typ == "select" and isinstance(f.get("options"), list) else []
            valid.append({"key": f"f{i}", "label": label, "type": typ, "options": opts})
        ident = secrets.token_hex(12)
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("INSERT INTO {} (id,name,fields,archived,created_by,source_order) VALUES(%s,%s,%s,0,%s,%s)")
                         .format(self.lists), (ident, name.strip()[:90], json.dumps(valid), str(user_id),
                                               self._next(conn, self.order_sequence)))
            self._audit(conn, ident, user_id, "list_create", {"name": name, "fields": valid})
        return ident

    def archive_list(self, list_id, user_id=""):
        if list_id in {ident for ident, _, _ in DEFAULTS}:
            return "builtin"
        with self.pg.transaction() as conn:
            row = self._locked_list(conn, list_id)
            if not row:
                return "not_found"
            conn.execute(sql.SQL("UPDATE {} SET archived=1 WHERE id=%s").format(self.lists), (list_id,))
            self._audit(conn, list_id, user_id, "list_delete", {"name": row["name"], "fields": json.loads(row["fields"])})
        return "ok"

    def _insert_entry(self, conn, list_id, value, user_id):
        ident = secrets.token_hex(12)
        conn.execute(sql.SQL("INSERT INTO {} (id,list_id,values_json,updated_by,updated_at) VALUES(%s,%s,%s,%s,%s)")
                     .format(self.entries), (ident, list_id, json.dumps(value), str(user_id), stamp()))
        self._audit(conn, list_id, user_id, "create", value, ident)
        return ident

    def upsert_entry(self, list_id, values, user_id, entry_id=None):
        with self.pg.transaction() as conn:
            row = self._locked_list(conn, list_id)
            if not row:
                return "list_not_found", ""
            cleaned = _validate_values(json.loads(row["fields"]), values)
            if not entry_id:
                return "ok", self._insert_entry(conn, list_id, cleaned, user_id)
            changed = conn.execute(sql.SQL("UPDATE {} SET values_json=%s,updated_by=%s,updated_at=%s "
                                           "WHERE id=%s AND list_id=%s").format(self.entries),
                                   (json.dumps(cleaned), str(user_id), stamp(), entry_id, list_id)).rowcount
            if not changed:
                return "entry_not_found", ""
            self._audit(conn, list_id, user_id, "update", cleaned, entry_id)
            return "ok", entry_id

    def delete_entry(self, list_id, entry_id, user_id):
        with self.pg.transaction() as conn:
            if not self._locked_list(conn, list_id):
                return "list_not_found"
            old = conn.execute(sql.SQL("DELETE FROM {} WHERE id=%s AND list_id=%s RETURNING values_json")
                               .format(self.entries), (entry_id, list_id)).fetchone()
            if not old:
                return "entry_not_found"
            self._audit(conn, list_id, user_id, "delete", json.loads(old["values_json"]), entry_id)
            return "ok"

    def bulk_entries(self, list_id, rows, user_id):
        if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
            raise ValueError("Provide 1-2,000 rows")
        with self.pg.transaction() as conn:
            row = self._locked_list(conn, list_id)
            if not row:
                return None
            fields = json.loads(row["fields"])
            values = [_validate_values(fields, x.get("values", x) if isinstance(x, dict) else x) for x in rows]
            return [self._insert_entry(conn, list_id, value, user_id) for value in values]

    def audit_history(self, limit=50, before=0):
        limit, before = int(limit), int(before)
        if not 1 <= limit <= 500 or before < 0:
            raise ValueError("Invalid audit cursor")
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(sql.SQL("SELECT a.*,l.name AS list_name FROM {} a LEFT JOIN {} l ON l.id=a.list_id "
                                        "WHERE (%s=0 OR a.id<%s) ORDER BY a.id DESC LIMIT %s")
                                .format(self.audit, self.lists), (before, before, limit+1)).fetchall()
        return [{"id": r["id"], "entry_id": r["entry_id"], "list_id": r["list_id"],
                 "list_name": r["list_name"], "actor": r["actor"], "action": r["action"],
                 "values": json.loads(r["values_json"] or "{}"), "created_at": r["created_at"]} for r in rows]

    def update_list(self, list_id, body, user_id):
        with self.pg.transaction() as conn:
            row = self._locked_list(conn, list_id)
            if not row:
                return None
            name = str(body.get("name", row["name"])).strip()[:90]
            fields = json.loads(row["fields"])
            raw = body.get("fields", fields)
            if not name or not isinstance(raw, list) or not 1 <= len(raw) <= 25:
                raise ValueError("Name and 1-25 fields required")
            existing = {f["key"] for f in fields}
            used, valid = set(), []
            for f in raw:
                if not isinstance(f, dict):
                    raise ValueError("Invalid field")
                typ, label = f.get("type"), str(f.get("label", "")).strip()[:60]
                if typ not in ("text", "number", "date", "select", "checkbox") or not label:
                    raise ValueError("Invalid field")
                key = str(f.get("key", ""))
                if key not in existing or key in used:
                    key = next("f"+str(i) for i in range(10000) if "f"+str(i) not in existing|used)
                used.add(key)
                opts = [str(v)[:80] for v in f.get("options", [])[:40]] if typ == "select" and isinstance(f.get("options"), list) else []
                valid.append({"key": key, "label": label, "type": typ, "options": opts})
            appearance = conn.execute(sql.SQL("SELECT color FROM {} WHERE list_id=%s").format(self.appearance), (list_id,)).fetchone()
            color = body.get("color", appearance["color"] if appearance else "default")
            if not isinstance(color, str) or (color not in {"default","red","blue","green","amber","purple","slate","teal","cyan","indigo","rose","orange","olive","brown","graphite","forest"} and not re.fullmatch(r"#[0-9a-fA-F]{6}", color)):
                raise ValueError("Invalid list color")
            if "color" in body:
                conn.execute(sql.SQL("INSERT INTO {} (list_id,color) VALUES(%s,%s) ON CONFLICT(list_id) DO UPDATE SET color=excluded.color")
                             .format(self.appearance), (list_id, color))
            if "fields" not in body:
                valid = fields
            conn.execute(sql.SQL("UPDATE {} SET name=%s,fields=%s WHERE id=%s").format(self.lists),
                         (name, json.dumps(valid), list_id))
            self._audit(conn, list_id, user_id, "list_update", {"name": name, "fields": valid, "color": color})
            return {"id": list_id, "name": name, "fields": valid, "color": color}
