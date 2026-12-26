"""Native knowledge and learning composition, with atomic index updates."""
from contextlib import contextmanager
import csv
import io
import json
from flask import g,jsonify,request
from api.routes import ai_knowledge,ai_settings
from backend.ai.ai_learning_routes import register_learning_routes
from backend.core.app_time import chicago_now
from backend.core.test_case_rules import is_auto_test_report,is_test_group_name


class KnowledgeDocuments:
    def __init__(self,state,index):
        self.state=state
        self.index=index
    def read(self):return self.state.read()
    @contextmanager
    def edit(self):
        with self.state.edit(after_change=self.index.sync_transaction) as items:
            yield items
    def sync(self,_items):
        with self.state.edit(after_change=self.index.sync_transaction,force_sync=True):
            pass
    def enrich(self,limit):return self.index.enrich(limit)
    def stats(self):return self.index.stats()


def excluded(case):
    return bool(is_auto_test_report(case) or str(case.get("board_stage") or "").lower()=="test"
                or is_test_group_name(case.get("group_name") or case.get("group") or ""))


class NoFiles:
    """Without a verified bucket the text is still kept and searched, only the original is not."""
    def read(self,item):return None
    def keep(self,item,raw,ext):raise OSError("Verified knowledge storage unavailable")
    def drop(self,item):pass


def register(app,services,ai,*,files=None):
    document=KnowledgeDocuments(services.document("ai-maintenance-knowledge",list),services.knowledge_index)
    def trainer():return g.native_actor["role"]=="developer"
    def owner():return str(g.native_actor["id"])
    ai_knowledge.register(app,app.logger,document,trainer,document.read,document.edit,
        services.cases.report_candidates,excluded,lambda:chicago_now().isoformat(timespec="seconds"),owner,ai,
        files=files or NoFiles(),sync_on_analytics=False)
    ai_settings.register(app,trainer,lambda:None,services.ai_settings)  # the session guard checks the CSRF token of every write
    register_learning_routes(app,services.learning,services.chats,owner,trainer,services.cases.report_candidates,excluded,lambda fn:fn)

    @app.route("/api/ai/fleet-knowledge",methods=["GET","POST"])
    def api_ai_native_fleet_knowledge():
        if not trainer():return jsonify(error="forbidden"),403
        store=services.fleet_knowledge
        if request.method=="GET":return jsonify(store.stats())
        with store.connect() as conn:
            result=store.ingest_transaction(conn,[c for c in services.cases.report_candidates() if not excluded(c)])
        return jsonify(ok=True,stats=store.stats(),**result)

    @app.post("/api/ai/fleet-knowledge/import-csv")
    def api_ai_native_fleet_csv():
        if not trainer():return jsonify(error="forbidden"),403
        upload=request.files.get("file")
        if not upload or not (upload.filename or "").lower().endswith(".csv"):return jsonify(error="Choose a CSV file."),400
        raw=upload.read(25*1024*1024+1)
        if len(raw)>25*1024*1024:return jsonify(error="CSV is larger than 25 MB."),413
        aliases={"ID":"id","Reported By":"driver_name","Group":"group_name","Assigned To":"agent_name",
            "Status":"status","Opened":"opened_at","Closed":"closed_at","Description":"description","Notes":"notes"}
        rows={}
        try:
            for n,row in enumerate(csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))):
                if n>=50000:raise ValueError("CSV row limit exceeded.")
                normalized={str(k or "").strip():v for k,v in row.items() if k is not None}
                for old,new in aliases.items():
                    if old in normalized and new not in normalized:normalized[new]=normalized[old]
                for key in ("report_data","media"):
                    if isinstance(normalized.get(key),str) and normalized[key].strip().startswith(("{","[")):
                        normalized[key]=json.loads(normalized[key])
                cid=str(normalized.get("id") or "").strip()
                if cid and len(cid)<=160 and not excluded(normalized):
                    normalized["id"]=cid
                    rows[cid]=normalized
        except (ValueError,csv.Error):
            return jsonify(error="Invalid UTF-8 CSV or row limit exceeded."),400
        store=services.fleet_knowledge
        with store.connect() as conn:
            canonical={str(c.get("id")) for c in services.cases.report_candidates()}
            result=store.ingest_transaction(conn,[c for cid,c in rows.items() if cid not in canonical])
        return jsonify(ok=True,rows=len(rows),stats=store.stats(),**result)
