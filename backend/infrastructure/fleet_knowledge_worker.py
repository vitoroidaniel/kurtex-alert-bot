"""Durable case-event consumer for fleet knowledge. Checkpoint and index
changes commit together, so retries and worker replacement cannot skip work."""
import json
import re
import logging
import time
from psycopg import sql
from backend.core.test_case_rules import is_auto_test_report,is_test_group_name
from backend.infrastructure.postgres_fleet_knowledge import PostgresFleetKnowledgeStore

log=logging.getLogger(__name__)
CHECKPOINT="worker_fleet_knowledge_cursor_v1"


def verify_worker_activation(pg,ident,manifest):
    if not re.fullmatch(r"[a-f0-9]{32}",ident or "") or not re.fullmatch(r"[a-f0-9]{64}",manifest or ""):
        raise ValueError("Verified import and final manifest required")
    with pg.transaction(read_only=True) as conn:
        name=conn.execute("SELECT current_database() AS name").fetchone()["name"]
        if name!="kurtex_live_"+ident:raise RuntimeError("Business worker requires final Kurtex database")
        row=conn.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1").fetchone()
        evidence=row["report"] if row else {}
        if not isinstance(evidence,dict) or evidence.get("database")!=name or evidence.get("import_id")!=ident or evidence.get("manifest_sha256")!=manifest or any(evidence.get(k) is not True for k in ("application_ready","write_frozen","exact_rows_verified","financial_cents_match","external_attachments_verified")):
            raise RuntimeError("Final migration gates incomplete")
        if conn.execute("SHOW default_transaction_read_only").fetchone()["default_transaction_read_only"]!="off":
            raise RuntimeError("Final database must accept writes")


class FleetKnowledgeWorker:
    def __init__(self,pg,ident):
        if not re.fullmatch(r"[a-f0-9]{32}",ident or ""):raise ValueError("Invalid import")
        self.pg=pg
        self.index=PostgresFleetKnowledgeStore(pg,"kurtex_ai_"+ident)
        self.meta=sql.Identifier("kurtex_core_"+ident,"meta")
        self.events=sql.Identifier("kurtex_domain_"+ident,"case_events")
        self.cases=sql.Identifier("kurtex_domain_"+ident,"cases")

    def run_once(self,limit=50):
        if type(limit) is not int or not 1<=limit<=200:raise ValueError("Invalid batch size")
        with self.index.connect() as conn:
            conn.execute(sql.SQL("INSERT INTO {} (key,value) VALUES(%s,'0') ON CONFLICT(key) DO NOTHING").format(self.meta),(CHECKPOINT,))
            cursor=int(conn.execute(sql.SQL("SELECT value FROM {} WHERE key=%s FOR UPDATE").format(self.meta),(CHECKPOINT,)).fetchone()["value"])
            if cursor<0:raise ValueError("Invalid worker checkpoint")
            events=conn.execute(sql.SQL("SELECT id,case_id FROM {} WHERE id>%s ORDER BY id LIMIT %s").format(self.events),(cursor,limit)).fetchall()
            if not events:return 0
            ids=list(dict.fromkeys(str(e["case_id"]) for e in events))
            rows=conn.execute(sql.SQL("SELECT id,data_json FROM {} WHERE id=ANY(%s)").format(self.cases),(ids,)).fetchall()
            current={r["id"]:json.loads(r["data_json"]) for r in rows}
            accepted=[]
            for cid in ids:
                case=current.get(cid)
                if case is not None and str(case.get("id"))!=cid:raise ValueError("Case identity mismatch")
                if case is None or is_auto_test_report(case) or str(case.get("board_stage") or "").lower()=="test" or is_test_group_name(case.get("group_name") or case.get("group")):
                    # Do not add a permanent manual-deletion tombstone: a restored
                    # case may become eligible again. Existing tombstones remain.
                    conn.execute("DELETE FROM fleet_cases WHERE case_id=%s",(cid,))
                else:accepted.append(case)
            self.index.ingest_transaction(conn,accepted)
            conn.execute(sql.SQL("UPDATE {} SET value=%s WHERE key=%s").format(self.meta),(str(events[-1]["id"]),CHECKPOINT))
            return len(events)

    def run(self,shutdown,on_progress):
        while not shutdown.is_set():
            try:
                n=self.run_once()
                on_progress(time.monotonic())
                if n==0:shutdown.wait(3)
            except Exception as exc:
                log.warning("Fleet knowledge batch failed: %s",type(exc).__name__)
                shutdown.wait(5)
