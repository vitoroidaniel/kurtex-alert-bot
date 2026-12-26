"""Transactional PostgreSQL recycle bin. No purge, object deletion or live DDL."""
import hashlib
import json
from psycopg import sql
from backend.infrastructure.postgres_board_management import BoardManagement
from backend.infrastructure.postgres_board_configuration import lock_board,allowed_stages_in_transaction
from backend.infrastructure.postgres_workspace import is_maintenance_report,workspace_revision,now_iso
from backend.infrastructure.postgres_case_expenses import encoded
from backend.infrastructure.case_domain_migration import TABLES
from backend.ai.fleet_expenses import case_total_cents

def digest(raw):return hashlib.sha256(raw.encode("utf-8")).hexdigest()

class Recovery:
    def __init__(self,workspace):
        self.board=BoardManagement(workspace)
        self.pg=workspace.pg
        self.schema=workspace.schema
        self.core=workspace.core_schema
        self.persistence=self.board.persistence
    def t(self,name):return sql.Identifier(self.schema,name)
    def developer(self,actor):
        if actor.get("role")!="developer" or not actor.get("id"):raise PermissionError("Developer access required.")
    def archive(self,actor,cid,revision):
        if actor.get("role") not in ("developer","super_admin"):raise PermissionError("Manager access required.")
        with self.pg.transaction() as conn:
            lock_board(conn,self.core)
            row=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s FOR UPDATE").format(self.t("cases")),(cid,)).fetchone()
            if not row:raise LookupError("Case not found.")
            raw=row["data_json"];case=json.loads(raw)
            if str(case.get("id"))!=cid or not is_maintenance_report(case):raise ValueError("Invalid maintenance case.")
            if (case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer":raise PermissionError("Test case is read-only.")
            if workspace_revision(case)!=revision:raise ValueError("Case changed. Reload before deleting.")
            children={}
            for table in ("case_notes","case_attachments"):
                children[table]=[dict(r) for r in conn.execute(sql.SQL("SELECT * FROM {} WHERE case_id=%s ORDER BY id FOR UPDATE").format(self.t(table)),(cid,))]
            record=conn.execute(sql.SQL("INSERT INTO {} (case_id,snapshot_json,sha256,deleted_at,actor_id,actor_name) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id").format(self.t("case_recycle_bin")),
                (cid,raw,digest(raw),now_iso(),str(actor["id"]),actor["name"])).fetchone()["id"]
            child_raw=encoded(children)
            conn.execute(sql.SQL("INSERT INTO {} (archive_id,payload,sha256) VALUES(%s,%s,%s)").format(self.t("case_recycle_children")),(record,child_raw,digest(child_raw)))
            for table in children:conn.execute(sql.SQL("DELETE FROM {} WHERE case_id=%s").format(self.t(table)),(cid,))
            conn.execute(sql.SQL("DELETE FROM {} WHERE alert_id=%s").format(self.board.alerts),(cid,))
            conn.execute(sql.SQL("DELETE FROM {} WHERE id=%s").format(self.t("cases")),(cid,))
            self.persistence.forget(conn,cid)
            self.board._clean_order(conn,{cid})
            # Preserve historical event and financial audit rows; the new
            # deletion event itself contains no sensitive case summary.
            self.persistence.append_event(conn,{"id":cid,"updated_at":now_iso()},"deleted",actor["id"],actor["name"])
        return {"case_id":cid,"mode":"permanent","archive_id":record,"recoverable":True,"file_cleanup_pending":False}
    def _snapshot(self,conn,cid):
        row=conn.execute(sql.SQL("SELECT r.*,c.payload,c.sha256 AS child_sha FROM {} r LEFT JOIN {} c ON c.archive_id=r.id WHERE r.case_id=%s ORDER BY r.id DESC LIMIT 1").format(self.t("case_recycle_bin"),self.t("case_recycle_children")),(cid,)).fetchone()
        if not row:raise LookupError("No archived case available.")
        if digest(row["snapshot_json"])!=row["sha256"]:raise ValueError("Archived case checksum mismatch.")
        if not row["payload"] or digest(row["payload"])!=row["child_sha"]:raise ValueError("Exact child archive unavailable or invalid.")
        case=json.loads(row["snapshot_json"]);children=json.loads(row["payload"])
        if str(case.get("id"))!=cid or set(children)!={"case_notes","case_attachments"}:raise ValueError("Archive identity mismatch.")
        for table,rows in children.items():
            cols={k for k,_ in TABLES[table]}
            if any(set(r)!=cols or r["case_id"]!=cid for r in rows):raise ValueError("Archived child identity mismatch.")
        if conn.execute(sql.SQL("SELECT 1 FROM {} WHERE id=%s").format(self.t("cases")),(cid,)).fetchone():raise ValueError("Case already exists.")
        return row,case,children
    def list_deleted(self):
        with self.pg.transaction(read_only=True) as conn:
            rows=conn.execute(sql.SQL("SELECT DISTINCT ON (r.case_id) r.case_id,r.deleted_at,r.actor_name,r.snapshot_json,c.archive_id FROM {} r LEFT JOIN {} c ON c.archive_id=r.id WHERE NOT EXISTS(SELECT 1 FROM {} a WHERE a.id=r.case_id) ORDER BY r.case_id,r.id DESC").format(self.t("case_recycle_bin"),self.t("case_recycle_children"),self.t("cases"))).fetchall()
            result=[]
            for row in sorted(rows,key=lambda x:x["deleted_at"],reverse=True)[:100]:
                case=json.loads(row["snapshot_json"])
                result.append({k:row[k] for k in ("case_id","deleted_at","actor_name")}|{k:case.get(k) or "" for k in ("unit_number","amount","status")}|{"recoverable":row["archive_id"] is not None})
            return result
    def preview(self,actor,cid):
        self.developer(actor)
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            row,case,children=self._snapshot(conn,cid)
            return {"current":{"status":"deleted"},"backup":{k:case.get(k) for k in ("id","unit_number","amount","status","driver_name","issue_text")},
                "archive_id":row["id"],"checksum":row["sha256"],"child_checksum":row["child_sha"],"financial_cents":case_total_cents(case),
                "notes":len(children["case_notes"]),"attachments":len(children["case_attachments"])}
    def restore(self,actor,cid,archive_id,checksum,child_checksum):
        self.developer(actor)
        with self.pg.transaction() as conn:
            lock_board(conn,self.core)
            # Serialize against creation by the same case ID.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("case:"+cid,))
            row,case,children=self._snapshot(conn,cid)
            if (row["id"],row["sha256"],row["child_sha"])!=(archive_id,checksum,child_checksum):raise ValueError("Archive changed. Preview again.")
            case.pop("_board_move_undo",None)
            if case.get("board_stage") not in allowed_stages_in_transaction(conn,self.core):case["board_stage"]=""
            case["updated_at"]=now_iso()
            case.setdefault("workspace_history",[]).append({"action":"restore_deleted","author":actor["name"],"author_id":str(actor["id"]),"created_at":case["updated_at"],"source":"recycle-bin"})
            self.persistence.save(conn,case,create=True,event="restore_deleted",actor_id=actor["id"],actor_name=actor["name"])
            for table,rows in children.items():
                cols=[k for k,_ in TABLES[table]]
                for child in rows:
                    conn.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(self.t(table),sql.SQL(",").join(map(sql.Identifier,cols)),sql.SQL(",").join(sql.Placeholder() for _ in cols)),[child[k] for k in cols])
            return {"changed":True,"case_id":cid,"financial_cents":case_total_cents(case),"warning":"Stored references restored. External file bytes require separate verification."}
    def audit(self,cid=None):
        with self.pg.transaction(read_only=True) as conn:
            return [dict(r) for r in conn.execute(sql.SQL("SELECT * FROM {} WHERE (%s::text IS NULL OR case_id=%s) ORDER BY id DESC LIMIT 100").format(self.t("financial_audit")),(cid,cid))]
    def sizes(self):
        """How much each part of the imported data takes, indexes included."""
        ident=self.schema.rsplit("_",1)[1]
        with self.pg.transaction(read_only=True) as conn:
            return [dict(r) for r in conn.execute("""SELECT split_part(n.nspname,'_',2) AS name,sum(pg_total_relation_size(c.oid))::bigint AS bytes
                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE c.relkind='r' AND n.nspname LIKE %s GROUP BY n.nspname ORDER BY bytes DESC""",("kurtex\\_%\\_"+ident,))]
    def expense_diagnostics(self,cid=""):
        from backend.storage.backup_ops import diagnose_expenses
        with self.pg.transaction(read_only=True) as conn:
            query=sql.SQL("SELECT id,amount,data_json FROM {}").format(self.t("cases"))
            rows=conn.execute(query+sql.SQL(" WHERE id=%s"),(cid,)) if cid else conn.execute(query+sql.SQL(" ORDER BY id"))
            return diagnose_expenses(((r["id"],r["amount"],r["data_json"]) for r in rows),cid)
    def diagnostics(self,integrity=False):
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            counts=conn.execute(sql.SQL("SELECT count(*) AS cases,count(*) FILTER (WHERE trim(coalesce(amount,''))<>'') AS stored_amounts FROM {}").format(self.t("cases"))).fetchone()
            result=dict(counts,engine="postgresql",audit_records=conn.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(self.t("financial_audit"))).fetchone()["n"])
            if not integrity:return result
            issues=[];total=0
            for row in conn.execute(sql.SQL("SELECT id,data_json FROM {}").format(self.t("cases"))):
                try:
                    case=json.loads(row["data_json"])
                    if str(case.get("id"))!=row["id"]:raise ValueError()
                    total+=case_total_cents(case)
                except (ValueError,TypeError,AttributeError):issues.append("case identity or financial parse error")
            for row in conn.execute(sql.SQL("SELECT snapshot_json,sha256 FROM {}").format(self.t("case_recycle_bin"))):
                if digest(row["snapshot_json"])!=row["sha256"]:issues.append("recycle checksum mismatch")
            for row in conn.execute(sql.SQL("SELECT payload,sha256 FROM {}").format(self.t("case_recycle_children"))):
                if digest(row["payload"])!=row["sha256"]:issues.append("child archive checksum mismatch")
            for table in ("case_notes","case_attachments"):
                n=conn.execute(sql.SQL("SELECT count(*) AS n FROM {} n WHERE NOT EXISTS(SELECT 1 FROM {} c WHERE c.id=n.case_id)").format(self.t(table),self.t("cases"))).fetchone()["n"]
                if n:issues.append(table+" orphan rows: "+str(n))
            return dict(result,integrity=[["ok"]] if not issues else [[x] for x in issues[:50]],issue_count=len(issues),financial_cents=total,
                        scope="logical case and archive checks; physical backup and restore not verified")
