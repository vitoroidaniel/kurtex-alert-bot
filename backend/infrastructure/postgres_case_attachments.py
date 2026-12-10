"""Native PostgreSQL attachment and invoice metadata repository.

The object storage service validates original bytes before invoking this writer.
Metadata changes, history, normalized projections and case events are atomic.
No original file is deleted by this repository.
"""
import json
import re
from datetime import datetime, timezone

from psycopg import sql
from backend.core.attachment_transitions import apply_attachment
from backend.infrastructure.postgres_case_expenses import encoded


class PostgresCaseAttachments:
    def __init__(self,pg,schema,core_schema,*,is_maintenance_report):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated case rehearsal schemas are supported")
        if core_schema!="kurtex_core_"+schema.removeprefix("kurtex_domain_"):
            raise ValueError("Case and core schemas must belong to the same import")
        self.pg=pg
        self.cases=sql.Identifier(schema,"cases")
        self.attachments=sql.Identifier(schema,"case_attachments")
        self.events=sql.Identifier(schema,"case_events")
        self.event_seq=sql.Identifier(schema,"case_event_write_id_seq")
        self.meta=sql.Identifier(core_schema,"meta")
        self.is_maintenance_report=is_maintenance_report

    def mutate(self,actor,case_id,**kwargs):
        if not actor.get("id") or actor.get("role") not in ("agent","manager","admin","super_admin","developer"):
            raise PermissionError("Authenticated case access required")
        if not isinstance(case_id,str) or not 1<=len(case_id)<=160:
            raise ValueError("Invalid case ID")
        with self.pg.transaction() as conn:
            row=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s FOR UPDATE").format(self.cases),(case_id,)).fetchone()
            case=json.loads(row["data_json"]) if row else None
            if case is not None and str(case.get("id"))!=case_id:
                raise ValueError("Stored case identity mismatch")
            changed,result=apply_attachment(case,actor,now_iso=lambda:datetime.now(timezone.utc).isoformat(),
                                            is_maintenance_report=self.is_maintenance_report,**kwargs)
            if not changed:
                return result
            entries=[a for a in case.get("workspace_attachments") or [] if isinstance(a,dict) and a.get("id")]
            ids=[str(a["id"]) for a in entries]
            if len(set(ids))!=len(ids):
                raise ValueError("Duplicate attachment IDs")
            media=case.get("media") if isinstance(case.get("media"),list) else []
            conn.execute(sql.SQL("UPDATE {} SET data_json=%s,updated_at=%s,attachment_count=%s WHERE id=%s")
                         .format(self.cases),(encoded(case),case.get("updated_at"),len(entries)+len(media),case_id))
            for item in entries:
                affected=conn.execute(sql.SQL(
                    "INSERT INTO {} AS current_attachment (id,case_id,name,size,extension,category,proof_type,description,"
                    "version_num,versions_json,uploaded_by,uploaded_by_id,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name,size=excluded.size,extension=excluded.extension,"
                    "category=excluded.category,proof_type=excluded.proof_type,description=excluded.description,"
                    "version_num=excluded.version_num,versions_json=excluded.versions_json "
                    "WHERE current_attachment.case_id=excluded.case_id"
                ).format(self.attachments),(str(item["id"]),case_id,str(item.get("name") or ""),int(item.get("size") or 0),
                    str(item.get("extension") or ""),str(item.get("category") or "attachment"),str(item.get("proof_type") or ""),
                    str(item.get("description") or ""),int(item.get("version_num") or 1),encoded(item.get("versions") or []),
                    str(item.get("uploaded_by") or ""),str(item.get("uploaded_by_id") or ""),str(item.get("created_at") or ""))).rowcount
                if affected!=1:
                    raise ValueError("Attachment identity collision")
            conn.execute(sql.SQL("DELETE FROM {} WHERE case_id=%s AND NOT(id=ANY(%s::text[]))")
                         .format(self.attachments),(case_id,ids))
            conn.execute(sql.SQL("INSERT INTO {} AS current_meta (key,value) VALUES('cases_version','1') "
                                 "ON CONFLICT(key) DO UPDATE SET value=(current_meta.value::bigint+1)::text").format(self.meta))
            event_id=conn.execute("SELECT nextval(%s::regclass) AS id",(self.event_seq.as_string(conn),)).fetchone()["id"]
            summary={"status":str(case.get("status") or ""),"agent_id":case.get("agent_id"),"board_stage":str(case.get("board_stage") or ""),
                     "board_rank":float(case.get("board_rank") or 0),"priority":str(case.get("priority") or "normal"),"unit_number":str(case.get("unit_number") or "")}
            conn.execute(sql.SQL("INSERT INTO {} (id,case_id,event_type,actor_id,actor_name,summary_json,created_at) "
                                 "VALUES(%s,%s,'updated',%s,%s,%s,%s)").format(self.events),
                         (event_id,case_id,str(actor["id"]),str(actor.get("name") or ""),encoded(summary),
                          str(case.get("updated_at") or case.get("opened_at") or "")))
            return result
