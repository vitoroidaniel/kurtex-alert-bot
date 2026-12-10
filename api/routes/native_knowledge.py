"""Native knowledge and learning composition, with atomic index updates."""
from contextlib import contextmanager
from flask import g,jsonify,request
from api.routes import ai_knowledge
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


def register(app,services,ai):
    document=KnowledgeDocuments(services.document("ai-maintenance-knowledge",list),services.knowledge_index)
    def trainer():return g.native_actor["role"]=="developer"
    def owner():return str(g.native_actor["id"])
    ai_knowledge.register(app,app.logger,document,trainer,document.read,document.edit,
        services.cases.report_candidates,excluded,lambda:chicago_now().isoformat(timespec="seconds"),owner,ai,
        sync_on_analytics=False)
    register_learning_routes(app,services.learning,services.chats,owner,trainer,services.cases.report_candidates,excluded,lambda fn:fn)

    @app.route("/api/ai/fleet-knowledge",methods=["GET","POST"])
    def api_ai_native_fleet_knowledge():
        if not trainer():return jsonify(error="forbidden"),403
        store=services.fleet_knowledge
        if request.method=="GET":return jsonify(store.stats())
        with store.connect() as conn:
            result=store.ingest_transaction(conn,[c for c in services.cases.report_candidates() if not excluded(c)])
        return jsonify(ok=True,stats=store.stats(),**result)
