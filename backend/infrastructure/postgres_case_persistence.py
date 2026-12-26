"""Native case projections and event/version persistence for PostgreSQL.

A caller holds the case lock for all updates; create uses a plain INSERT so an
existing case ID can never be silently overwritten. Child state remains owned
by its dedicated notes and attachment repositories.
"""
import math
from psycopg import sql
from backend.infrastructure.case_event_cursor import next_case_event
from backend.infrastructure.postgres_case_expenses import encoded
from backend.infrastructure.case_domain_migration import TABLES
from backend.infrastructure.store_runtime_schema import UTC_TEXT
from backend.storage.unit_tags import equipment_map,unit_tags


def projection(case):
    def integer(value):
        return int(value) if value is not None and str(value).strip() else None
    def text(key, default=""):
        return str(case.get(key) or default)
    rank=float(case.get("board_rank") or 0)
    if not math.isfinite(rank):
        raise ValueError("Invalid board rank")
    notes=[n for n in case.get("workspace_notes") or [] if isinstance(n,dict)]
    attachments=[a for a in case.get("workspace_attachments") or [] if isinstance(a,dict) and a.get("id")]
    media=case.get("media") if isinstance(case.get("media"),list) else []
    return dict(id=text("id"),status=text("status","open"),agent_id=integer(case.get("agent_id")),
                opened_at=text("opened_at"),assigned_at=case.get("assigned_at"),reported_at=case.get("reported_at"),
                closed_at=case.get("closed_at"),updated_at=case.get("updated_at"),report_msg_id=integer(case.get("report_msg_id")),
                unit_number=text("unit_number"),driver_name=text("driver_name"),group_name=text("group_name"),source=text("source","telegram"),
                workspace_request_id=case.get("workspace_request_id"),created_by_id=str(case["created_by_id"]) if case.get("created_by_id") is not None else None,
                data_json=encoded(case),board_stage=text("board_stage"),board_rank=rank,priority=text("priority","normal"),
                vehicle_type=text("vehicle_type"),issue_text=text("issue_text",text("description")),shop_info=text("shop_info"),
                amount=text("amount"),load_type=text("load_type"),pickup=text("pickup"),delivery=text("delivery"),
                notes_count=sum(not n.get("deleted_at") for n in notes),attachment_count=len(attachments)+len(media))


class CasePersistence:
    def __init__(self,schema,core_schema):
        self.cases=sql.Identifier(schema,"cases")
        self.events=sql.Identifier(schema,"case_events")
        self.event_sequence=sql.Identifier(schema,"case_event_write_id_seq")
        self.meta=sql.Identifier(core_schema,"meta")
        self.units=sql.Identifier(core_schema,"case_units")
        self.unit_history=sql.Identifier(core_schema,"unit_number_history")
        self.versions=sql.Identifier(core_schema,"case_field_versions")

    def save(self,conn,case,*,create=False,event="updated",actor_id="",actor_name=""):
        cols=[c for c,_ in TABLES["cases"]]
        values=projection(case)
        if not values["id"]:
            raise ValueError("Case ID required")
        if create:
            conn.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                self.cases,sql.SQL(",").join(map(sql.Identifier,cols)),
                sql.SQL(",").join(sql.Placeholder() for _ in cols)),[values[k] for k in cols])
        else:
            old=conn.execute(sql.SQL("SELECT unit_number FROM {} WHERE id=%s").format(self.cases),(values["id"],)).fetchone()
            if old and old["unit_number"]!=values["unit_number"]:
                conn.execute(sql.SQL("INSERT INTO {} (case_id,original,replacement,changed_at) VALUES(%s,%s,%s,"+UTC_TEXT+")").format(self.unit_history),
                             (values["id"],old["unit_number"],values["unit_number"]))
            fields=[c for c in cols if c!="id"]
            changed=conn.execute(sql.SQL("UPDATE {} SET {} WHERE id=%s").format(
                self.cases,sql.SQL(",").join(sql.SQL("{}=%s").format(sql.Identifier(k)) for k in fields)),
                [values[k] for k in fields]+[values["id"]]).rowcount
            if changed!=1:
                raise LookupError("Case not found")
        self.index_units(conn,case)
        self.append_event(conn,case,event,actor_id,actor_name)

    def index_units(self,conn,case):
        """The searchable list of units of one case, the same as unit_tags keeps in SQLite."""
        raw=str(case.get("unit_number") or "")
        kinds=equipment_map(case)
        wanted=[(position,tag,raw,kinds.get(tag,"")) for position,tag in enumerate(unit_tags(raw))]
        columns=("position","unit_number","source_text","equipment_type")
        found=[tuple(row[c] for c in columns) for row in conn.execute(
            sql.SQL("SELECT position,unit_number,source_text,equipment_type FROM {} WHERE case_id=%s ORDER BY position").format(self.units),(str(case["id"]),))]
        if found==wanted:return
        conn.execute(sql.SQL("DELETE FROM {} WHERE case_id=%s").format(self.units),(str(case["id"]),))
        for row in wanted:
            conn.execute(sql.SQL("INSERT INTO {} (case_id,position,unit_number,source_text,equipment_type) VALUES(%s,%s,%s,%s,%s)").format(self.units),(str(case["id"]),*row))

    def forget(self,conn,case_id):
        """What SQLite removes together with a case."""
        for table in (self.units,self.versions):
            conn.execute(sql.SQL("DELETE FROM {} WHERE case_id=%s").format(table),(case_id,))

    def append_event(self,conn,case,event,actor_id,actor_name):
        summary={k:case.get(k) for k in ("status","agent_id","board_stage","board_rank","priority","unit_number")}
        event_id=next_case_event(conn,self.meta,self.event_sequence)
        conn.execute(sql.SQL("INSERT INTO {} (id,case_id,event_type,actor_id,actor_name,summary_json,created_at) "
                             "VALUES(%s,%s,%s,%s,%s,%s,%s)").format(self.events),
                     (event_id,str(case["id"]),event,str(actor_id or ""),str(actor_name or ""),encoded(summary),
                      str(case.get("updated_at") or case.get("opened_at") or "")))
