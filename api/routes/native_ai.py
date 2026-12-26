"""Kurtex AI on PostgreSQL: the shared chat with the repositories of the import."""
import json
from pathlib import Path

from flask import g

from api import native_chat
from api.routes import ai_chat
from api.routes.native_common import agents
from api.routes.native_workspace import can_move, category_resolver
from backend.ai import ai_settings
from backend.ai.ai_research import search_research
from backend.core.case_presentation import serialize_case
from backend.storage.document_state import StateImportError
from backend.storage.user_notifications import notify

PARTS_REFERENCE = Path(__file__).resolve().parents[2] / "backend" / "ai" / "parts_manual_ai.json"


def register(app, services, provider=None, *, web_search=search_research):
    """The chats themselves are registered by native_chat."""
    _, agent_person = agents(services)
    knowledge = services.document("ai-maintenance-knowledge", list)

    def configured():
        return provider is not None and provider.configured()

    def ai(*args, **kwargs):
        if not configured():
            raise RuntimeError("Workers AI is not configured")
        return provider._cf_ai(*args, **kwargs)

    def ai_stream(*args, **kwargs):
        if not configured():
            raise RuntimeError("Workers AI is not configured")
        return provider._cf_ai_stream(*args, **kwargs)

    def category(case):
        # The configured categories are read once per request.
        if not hasattr(g, "ai_resolve_category"):
            g.ai_resolve_category = category_resolver(services)
        return g.ai_resolve_category(case)

    def cases():
        if not hasattr(g, "ai_cases"):
            g.ai_cases = services.cases.report_candidates()
        return g.ai_cases

    def settings():
        try:
            return ai_settings.load(services.ai_settings().read())
        except Exception:
            app.logger.exception("AI settings unreadable; using the defaults")
            return ai_settings.load({})

    def document(name, missing):
        """These two exist only after somebody used them on the old database."""
        try:
            return services.document(name, list).read()
        except StateImportError:
            return missing()

    def user():
        return str(g.native_actor["id"])

    return ai_chat.register(
        app, app.logger, cf_ai=ai, cf_ai_stream=ai_stream, model=lambda: provider.model if configured() else "",
        connection=lambda: {"configured": configured()}, load_cases=cases, agent_person=agent_person, resolve_category=category,
        serialize_case=lambda case: serialize_case(case, resolve_category=category, can_reassign=lambda c: can_move(c, g.native_actor),
                                                   logger=app.logger, agent_person=agent_person),
        user_key=user, trainer=lambda: g.native_actor["role"] == "developer",
        user_chats=lambda: native_chat.read_chats(services.chats), save_user_chats=lambda chats: native_chat.save_chats(services.chats, chats),
        chat_store=lambda: services.chats, learning_store=lambda: services.learning, fleet_store=lambda: services.fleet_knowledge,
        read_knowledge=knowledge.read, knowledge_matches=lambda query, limit: services.knowledge_index.search(query, knowledge.read(), limit, sync=False),
        read_notes=lambda: document("knowledge-notes", list),
        parts_reference=lambda: document("mechanical-reference", lambda: json.loads(PARTS_REFERENCE.read_text(encoding="utf-8"))),
        current_settings=settings, web_search=web_search, notify=lambda *args: notify(user(), *args),
        case_access=lambda: g.native_actor["role"] == "developer" or "cases" in g.native_pages)
