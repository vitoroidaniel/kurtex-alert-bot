"""
Kurtex Bot API service.
Case data, authentication, AI and reporting endpoints; no desktop/mobile application.
"""
import base64, csv, hashlib, hmac, io, json, logging, os, re, secrets, time, uuid, urllib.parse, urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread, Lock
from functools import wraps, lru_cache
from backend.ai.ai_chat_store import ChatStore
from backend.ai.ai_learning import LearningStore
from backend.ai.ai_learning_routes import register_learning_routes
from backend.ai.fleet_knowledge import FleetKnowledgeStore
from backend.ai.ai_research import search_research
from backend.ai.ai_video import process_video, transcribe_audio, transcribe_audio_with_metadata, MAX_VIDEO_BYTES
from backend.ai.ai_intent import response_policy, retrieval_query as multilingual_retrieval_query, classify_task, needs_web_search, is_out_of_scope_query, out_of_scope_refusal, TASK_WORDS
from backend.ai.maintenance_ai import INSPECTION_POLICY, ranked_cases, tokens, knowledge_excerpt, COMPONENTS

from backend.core.app_time import CENTRAL_TZ, chicago_date_str, chicago_now, chicago_timestamp
from backend.web_sso import register_web_sso
from backend.core.case_snapshot import CaseSnapshot, DataUnavailable, normalize as normalize_case
from backend.storage import case_store, db as kurtex_db
from flask import Flask, g, has_app_context, jsonify, render_template, request, session, redirect, Response, send_file, stream_with_context
try:
    from flask_sock import Sock
except ImportError:
    class Sock:
        def __init__(self, app):
            self.app = app
        def route(self, *_args, **_kwargs):
            return lambda fn: fn
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

logger = logging.getLogger("api.server")
from api.runtime import RuntimeSettings, install_postgres_guard, register_runtime
RUNTIME_SETTINGS = RuntimeSettings.from_env()
install_postgres_guard(RUNTIME_SETTINGS)
DATA_DIR = RUNTIME_SETTINGS.data_dir
DATA_DIR.mkdir(parents=True, exist_ok=True)

def _api_session_secret() -> str:
    env_secret = (os.getenv("API_SESSION_SECRET", "") or os.getenv("DASHBOARD_SECRET", "")).strip()
    if env_secret:
        return env_secret
    secret_file = DATA_DIR / "dashboard_secret"  # Existing deployments must retain their signing key
    if secret_file.exists():
        existing = secret_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    value = secrets.token_urlsafe(48)
    secret_file.write_text(value, encoding="utf-8")
    try:
        secret_file.chmod(0o600)
    except OSError:
        pass
    return value

app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"),
            static_folder=str(Path(__file__).resolve().parents[1] / "static"))
app.secret_key = _api_session_secret()
sock = Sock(app)
app.config["MAX_CONTENT_LENGTH"] = 82 * 1024 * 1024
web_login_complete = register_web_sso(app, DATA_DIR, lambda: _current_allowed_pages())
chat_store = ChatStore(DATA_DIR)
learning_store = LearningStore(DATA_DIR / "ai_learning.sqlite3")
fleet_knowledge_store = FleetKnowledgeStore(DATA_DIR / "fleet_knowledge.sqlite3")
_ai_user_locks = [Lock() for _ in range(64)]

def ai_serialized(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            return jsonify({"error":"unauthorized"}),401
        if request.method in ("GET","HEAD"):
            return fn(*args, **kwargs)
        lock = _ai_user_locks[int(hashlib.sha256(_ai_user_key().encode()).hexdigest(),16) % 64]
        if not lock.acquire(blocking=False):
            return jsonify({"error":"A chat operation is still running. Please wait before retrying."}),409
        handed_to_stream = False
        try:
            res = fn(*args, **kwargs)
            if isinstance(res, Response) and res.is_streamed:
                inner = res.response
                def _guarded():
                    try:
                        for chunk in inner:
                            yield chunk
                    finally:
                        lock.release()
                res.response = _guarded()
                handed_to_stream = True
            return res
        finally:
            if not handed_to_stream:
                lock.release()
    return wrapped

# Persistent browser sign-in is bounded by the backend's signed-cookie lifetime.
# The browser cookie can outlive a tab, but a 30-day-old signature is rejected.
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=True, PERMANENT_SESSION_LIFETIME=timedelta(days=30))
BOT_TOKEN      = os.getenv("BOT_TOKEN", "")
API_PORT = RUNTIME_SETTINGS.port


case_snapshot = CaseSnapshot()

def load_cases():
    cases, stale = case_snapshot.read(DATA_DIR / "cases.json")
    if has_app_context():
        g.case_data_stale = stale
    return cases


_DEFAULT_LOAD_CASES = load_cases

@app.after_request
def api_headers(response):
    if not request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if getattr(g, "case_data_stale", False):
        response.headers["X-Case-Data-Stale"] = "true"
    return response

@app.errorhandler(DataUnavailable)
def data_unavailable(error):
    return jsonify({"error": str(error)}), 503

register_runtime(app, RUNTIME_SETTINGS)



from backend.domains.case_formatting import (
    valid_date,
    _duplicate_user_names,
    matches_agent,
    top_units_for,
    csv_cell,
    CHI_TZ,
    today_str,
    week_start_str,
    month_start_str,
    fmt_dt,
    norm_uname,
    case_local_date,
    fmt_secs,
    is_testing,
    is_history_test_case,
    build_phrase_pattern,
    TESTING_GROUPS,
    _TEST_GROUP_RE,
    is_auto_test_report,
    is_test_group_name,
)

AI_KNOWLEDGE_FILE = DATA_DIR / "ai_maintenance_knowledge.json"
AI_CHAT_FILE = DATA_DIR / "ai_chats.json"
KI_STATE_FILE = DATA_DIR / "kurtex_intelligence_state.json"
_ISSUE_SUMMARY_FILE = DATA_DIR / "issue_summaries.json"
KNOWLEDGE_FILE = DATA_DIR / "knowledge_notes.json"

from backend.domains.case_serialization import register_case_serialization
(
    _request_issue_categories,
    _resolve_case_category,
    serialize_case,
) = register_case_serialization(
    _workspace_can_move=lambda *args, **kwargs: _workspace_can_move(*args, **kwargs),
    logger=logger,
    data_dir=lambda: DATA_DIR,
    fmt_dt=lambda *args, **kwargs: fmt_dt(*args, **kwargs),
    case_local_date=lambda *args, **kwargs: case_local_date(*args, **kwargs),
    fmt_secs=lambda *args, **kwargs: fmt_secs(*args, **kwargs),
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
)

from api.routes.authorization import register_authorization
(
    ROLE_PERMISSION_DEFAULTS,
    ROLE_PERMISSION_PAGES,
    _load_role_permissions,
    _save_role_permissions,
    _website_role,
    _current_allowed_pages,
    _users_manager_only,
    api_developer_permissions,
    _developer_only,
    _current_viewer_role,
) = register_authorization(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
)

from api.routes.auth import register_auth
(
    verify_telegram_login,
    get_bot_username,
    _remembered_web_accounts,
    _web_remember_grants,
    _write_web_remember_grants,
    _update_web_remember_grants,
    _finish_web_login,
    _write_remembered_web_accounts,
    _web_login_csrf_valid,
    telegram_auth,
    account_code_login,
    remembered_account_login,
    forget_accounts,
    forget_account,
    logout,
    login,
    index,
) = register_auth(
    app=app,
    data_dir=lambda: DATA_DIR,
    web_login_complete=lambda *args, **kwargs: web_login_complete(*args, **kwargs),
    BOT_TOKEN=BOT_TOKEN,
)

from api.routes.preferences import register_preferences
(
    api_overview_preferences,
    _INTERFACE_BOOL_FIELDS,
    _INTERFACE_PAGES,
    api_interface_preferences,
    api_home_grid_preferences,
) = register_preferences(
    app=app,
)

from backend.ai.provider import register_provider
(
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN,
    KURTEX_AI_MODEL,
    KURTEX_AI_SYSTEM,
    _ai_explicit_similar_case_request,
    _ai_visual_description_request,
    KURTEX_AI_FAST_TEXT_MODEL,
    _cf_ai_prepare,
    _extract_cf_text,
    _cf_ai,
    _cf_ai_stream,
) = register_provider(
    logger=logger,
)

from backend.ai.case_analytics import register_ai_analytics
(
    _sanitize_md_text,
    _clean_ai_issue_text,
    _clean_ai_notes_text,
    _is_fleet_recent_candidate,
    _ai_case_record,
    _parse_case_amount_usd,
    _compute_ai_fleet_analytics,
    _ai_problem_family,
    _ai_case_search_text,
    _ai_relevant_cases,
    _ai_similar_case_cards,
) = register_ai_analytics(
    fmt_dt=lambda *args, **kwargs: fmt_dt(*args, **kwargs),
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    is_history_test_case=lambda *args, **kwargs: is_history_test_case(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    _ai_clip=lambda *args, **kwargs: _ai_clip(*args, **kwargs),
)

from backend.ai.retrieval import register_ai_retrieval
(
    _ai_clip,
    _EXPLICIT_UNIT_RE,
    _NEGATED_UNIT_RE,
    _FLEET_SCOPE_RESET_RE,
    _UNIT_PRONOUN_REF_RE,
    _GENERAL_FLEET_LIST_RE,
    _UNIT_STOP_WORDS,
    _extract_excluded_unit,
    _extract_unit_from_text,
    _resolve_conversational_context,
    _ai_context,
) = register_ai_retrieval(
    learning_storage=lambda: learning_store,
    fleet_knowledge_storage=lambda: fleet_knowledge_store,
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    is_history_test_case=lambda *args, **kwargs: is_history_test_case(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    _ai_case_record=lambda *args, **kwargs: _ai_case_record(*args, **kwargs),
    _compute_ai_fleet_analytics=lambda *args, **kwargs: _compute_ai_fleet_analytics(*args, **kwargs),
    _ai_relevant_cases=lambda *args, **kwargs: _ai_relevant_cases(*args, **kwargs),
    _ai_knowledge_matches=lambda *args, **kwargs: _ai_knowledge_matches(*args, **kwargs),
    _read_knowledge=lambda *args, **kwargs: _read_knowledge(*args, **kwargs),
)

from backend.ai.fast_answers import register_ai_fast_answers
(
    _HOWTO_DIAGNOSTIC_RE,
    _MOST_RECENT_FOLLOWUP_RE,
    _CASE_LIST_INTENT_RE,
    _extract_requested_case_count,
    _format_fast_case_bullet,
    _FAST_GREETING_RE,
    _ANALYTICS_DEEP_LLM_RE,
    _COST_THRESHOLD_RE,
    _try_fast_analytics_answer,
    _BOARD_SUMMARY_QUERY_RE,
    _strip_live_board_context,
    _try_fast_board_summary_answer,
    _ai_live_board_cases,
    _ai_board_answer,
    _try_fast_case_query_answer,
    _read_ai_parts_manual,
    _ai_parts_matches,
) = register_ai_fast_answers(
    logger=logger,
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    is_history_test_case=lambda *args, **kwargs: is_history_test_case(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    _sanitize_md_text=lambda *args, **kwargs: _sanitize_md_text(*args, **kwargs),
    _is_fleet_recent_candidate=lambda *args, **kwargs: _is_fleet_recent_candidate(*args, **kwargs),
    _ai_case_record=lambda *args, **kwargs: _ai_case_record(*args, **kwargs),
    _parse_case_amount_usd=lambda *args, **kwargs: _parse_case_amount_usd(*args, **kwargs),
    _compute_ai_fleet_analytics=lambda *args, **kwargs: _compute_ai_fleet_analytics(*args, **kwargs),
    _ai_relevant_cases=lambda *args, **kwargs: _ai_relevant_cases(*args, **kwargs),
    _ai_clip=lambda *args, **kwargs: _ai_clip(*args, **kwargs),
    _extract_excluded_unit=lambda *args, **kwargs: _extract_excluded_unit(*args, **kwargs),
    _resolve_conversational_context=lambda *args, **kwargs: _resolve_conversational_context(*args, **kwargs),
    _maintenance_tokens=lambda *args, **kwargs: _maintenance_tokens(*args, **kwargs),
    _NEGATED_UNIT_RE=_NEGATED_UNIT_RE,
)

from api.routes.knowledge import register_knowledge
(
    _ai_knowledge_write_lock,
    _knowledge_serialized,
    _ai_is_trainer,
    _read_ai_knowledge,
    _knowledge_original_path,
    _save_knowledge_original,
    api_ai_knowledge_original,
    _write_ai_knowledge,
    _ai_chat_history_matches,
    _ai_knowledge_matches,
    api_ai_knowledge,
    api_ai_knowledge_upload,
    api_ai_knowledge_delete,
    api_fleet_knowledge,
    api_fleet_knowledge_csv,
    _read_knowledge,
    _write_knowledge,
    api_knowledge_notes,
    api_knowledge_note_item,
) = register_knowledge(
    app=app,
    logger=logger,
    chat_storage=lambda: chat_store,
    fleet_knowledge_storage=lambda: fleet_knowledge_store,
    path_ai_knowledge_file=lambda: AI_KNOWLEDGE_FILE,
    path_knowledge_file=lambda: KNOWLEDGE_FILE,
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    _ai_clip=lambda *args, **kwargs: _ai_clip(*args, **kwargs),
    _ai_user_key=lambda *args, **kwargs: _ai_user_key(*args, **kwargs),
    _now_iso=lambda *args, **kwargs: _now_iso(*args, **kwargs),
)

from backend.ai.chat_media import register_ai_media
(
    _extract_ai_chat_file,
) = register_ai_media(
    chat_storage=lambda: chat_store,
)

from api.routes.ai_chats import register_ai_chats
(
    _ai_user_key,
    _user_chats,
    _save_user_chats,
    _chat_title,
    _now_iso,
    api_ai_chats,
    api_ai_chat_item,
    api_ai_knowledge_options,
    api_ai_chat_file,
    api_ai_chat_file_delete,
    api_ai_chat_context,
    api_ai_status,
    _ai_web_search,
    api_video_transcript,
) = register_ai_chats(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    chat_storage=lambda: chat_store,
    ai_serialized=lambda *args, **kwargs: ai_serialized(*args, **kwargs),
    _strip_live_board_context=lambda *args, **kwargs: _strip_live_board_context(*args, **kwargs),
    _ai_is_trainer=lambda *args, **kwargs: _ai_is_trainer(*args, **kwargs),
    _read_ai_knowledge=lambda *args, **kwargs: _read_ai_knowledge(*args, **kwargs),
    _extract_ai_chat_file=lambda *args, **kwargs: _extract_ai_chat_file(*args, **kwargs),
    CLOUDFLARE_ACCOUNT_ID=CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN=CLOUDFLARE_API_TOKEN,
    KURTEX_AI_MODEL=KURTEX_AI_MODEL,
)

from api.routes.ai_assistant import register_ai_assistant
(
    _format_ai_context_block,
    _build_ai_system_prompt,
    _sse_frame,
    _ai_max_tokens_for,
    _finalize_ai_chat,
    api_ai_chat,
    _maintenance_tokens,
    _part_case_candidates,
    api_ai_related_cases,
    api_ai_test,
) = register_ai_assistant(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    chat_storage=lambda: chat_store,
    learning_storage=lambda: learning_store,
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    ai_serialized=lambda *args, **kwargs: ai_serialized(*args, **kwargs),
    _notify_user=lambda *args, **kwargs: _notify_user(*args, **kwargs),
    serialize_case=lambda *args, **kwargs: serialize_case(*args, **kwargs),
    _current_allowed_pages=lambda *args, **kwargs: _current_allowed_pages(*args, **kwargs),
    index=lambda *args, **kwargs: index(*args, **kwargs),
    _ai_explicit_similar_case_request=lambda *args, **kwargs: _ai_explicit_similar_case_request(*args, **kwargs),
    _ai_visual_description_request=lambda *args, **kwargs: _ai_visual_description_request(*args, **kwargs),
    _cf_ai=lambda *args, **kwargs: _cf_ai(*args, **kwargs),
    _cf_ai_stream=lambda *args, **kwargs: _cf_ai_stream(*args, **kwargs),
    _ai_case_record=lambda *args, **kwargs: _ai_case_record(*args, **kwargs),
    _ai_similar_case_cards=lambda *args, **kwargs: _ai_similar_case_cards(*args, **kwargs),
    _ai_clip=lambda *args, **kwargs: _ai_clip(*args, **kwargs),
    _resolve_conversational_context=lambda *args, **kwargs: _resolve_conversational_context(*args, **kwargs),
    _ai_context=lambda *args, **kwargs: _ai_context(*args, **kwargs),
    _strip_live_board_context=lambda *args, **kwargs: _strip_live_board_context(*args, **kwargs),
    _ai_live_board_cases=lambda *args, **kwargs: _ai_live_board_cases(*args, **kwargs),
    _ai_board_answer=lambda *args, **kwargs: _ai_board_answer(*args, **kwargs),
    _try_fast_case_query_answer=lambda *args, **kwargs: _try_fast_case_query_answer(*args, **kwargs),
    _ai_parts_matches=lambda *args, **kwargs: _ai_parts_matches(*args, **kwargs),
    _ai_is_trainer=lambda *args, **kwargs: _ai_is_trainer(*args, **kwargs),
    _read_ai_knowledge=lambda *args, **kwargs: _read_ai_knowledge(*args, **kwargs),
    _ai_user_key=lambda *args, **kwargs: _ai_user_key(*args, **kwargs),
    _user_chats=lambda *args, **kwargs: _user_chats(*args, **kwargs),
    _save_user_chats=lambda *args, **kwargs: _save_user_chats(*args, **kwargs),
    _chat_title=lambda *args, **kwargs: _chat_title(*args, **kwargs),
    _now_iso=lambda *args, **kwargs: _now_iso(*args, **kwargs),
    _ai_web_search=lambda *args, **kwargs: _ai_web_search(*args, **kwargs),
    CLOUDFLARE_ACCOUNT_ID=CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN=CLOUDFLARE_API_TOKEN,
    KURTEX_AI_MODEL=KURTEX_AI_MODEL,
    KURTEX_AI_SYSTEM=KURTEX_AI_SYSTEM,
)

from api.routes.developer import register_developer
(
    _DEV_SERVER_STARTED_AT,
    api_developer_phase2_status,
    api_developer_status,
    api_developer_test_telegram,
    api_developer_users,
    api_developer_user,
    api_developer_user_cases,
) = register_developer(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    today_str=lambda *args, **kwargs: today_str(*args, **kwargs),
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    serialize_case=lambda *args, **kwargs: serialize_case(*args, **kwargs),
    _website_role=lambda *args, **kwargs: _website_role(*args, **kwargs),
    _users_manager_only=lambda *args, **kwargs: _users_manager_only(*args, **kwargs),
    _developer_only=lambda *args, **kwargs: _developer_only(*args, **kwargs),
    _current_viewer_role=lambda *args, **kwargs: _current_viewer_role(*args, **kwargs),
    _read_ai_knowledge=lambda *args, **kwargs: _read_ai_knowledge(*args, **kwargs),
    CLOUDFLARE_ACCOUNT_ID=CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN=CLOUDFLARE_API_TOKEN,
    KURTEX_AI_MODEL=KURTEX_AI_MODEL,
    KURTEX_AI_FAST_TEXT_MODEL=KURTEX_AI_FAST_TEXT_MODEL,
    BOT_TOKEN=BOT_TOKEN,
)

from api.routes.part_search import register_part_search
(
    _PART_IMAGE_CACHE,
    _PART_IMAGE_CONTEXT,
    _PART_IMAGE_BAD_WORDS,
    _PART_IMAGE_GOOD_DOMAINS,
    _part_tokens,
    _serper_part_images,
    api_part_search,
    api_part_image,
) = register_part_search(
    app=app,
    logger=logger,
)

from api.routes.analytics import register_analytics
(
    _stats_cache_lock,
    _stats_cache,
    api_stats,
) = register_analytics(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    use_default_cases=lambda: load_cases is _DEFAULT_LOAD_CASES,
    top_units_for=lambda *args, **kwargs: top_units_for(*args, **kwargs),
    today_str=lambda *args, **kwargs: today_str(*args, **kwargs),
    week_start_str=lambda *args, **kwargs: week_start_str(*args, **kwargs),
    month_start_str=lambda *args, **kwargs: month_start_str(*args, **kwargs),
    norm_uname=lambda *args, **kwargs: norm_uname(*args, **kwargs),
    case_local_date=lambda *args, **kwargs: case_local_date(*args, **kwargs),
    fmt_secs=lambda *args, **kwargs: fmt_secs(*args, **kwargs),
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
)

from api.routes.intelligence import register_intelligence
(
    _ki_category,
    _ki_date,
    _ki_case_id,
    build_kurtex_intelligence,
    _load_ki_state,
    _save_ki_state,
    api_kurtex_intelligence,
    api_kurtex_intelligence_state,
    _home_timestamp,
    _home_case_active,
    _home_case_attention,
    api_home_briefing,
    _cached_home_briefing,
    api_home_agent_dashboard,
    api_home_notes,
    api_home_ai_summary,
) = register_intelligence(
    app=app,
    logger=logger,
    path_ki_state_file=lambda: KI_STATE_FILE,
    case_local_date=lambda *args, **kwargs: case_local_date(*args, **kwargs),
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    serialize_case=lambda *args, **kwargs: serialize_case(*args, **kwargs),
    _current_allowed_pages=lambda *args, **kwargs: _current_allowed_pages(*args, **kwargs),
    _cf_ai=lambda *args, **kwargs: _cf_ai(*args, **kwargs),
)

from api.routes.cases import register_cases
(
    _case_intelligence_cache,
    _case_intelligence_lock,
    _cached_case_intelligence_tags,
    api_cases,
    _case_telegram_media,
    api_workspace_telegram_media_delete,
    api_case_telegram_media,
    _ISSUE_SUMMARY_CACHE,
    _ISSUE_SUMMARY_LOCK,
    _ISSUE_SUMMARY_MAX_WORDS,
    _issue_summary_fallback,
    _issue_summary_clean,
    _issue_summary_load,
    _issue_summary_for,
    api_case_summary,
    _normalize_case_notes,
    api_case_detail,
) = register_cases(
    _workspace_actor=lambda *args, **kwargs: _workspace_actor(*args, **kwargs),
    _workspace_actor_read=lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs),
    _workspace_can_move=lambda *args, **kwargs: _workspace_can_move(*args, **kwargs),
    _workspace_can_manage=lambda *args, **kwargs: _workspace_can_manage(*args, **kwargs),
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    path_issue_summary_file=lambda: _ISSUE_SUMMARY_FILE,
    use_default_cases=lambda: load_cases is _DEFAULT_LOAD_CASES,
    valid_date=lambda *args, **kwargs: valid_date(*args, **kwargs),
    today_str=lambda *args, **kwargs: today_str(*args, **kwargs),
    week_start_str=lambda *args, **kwargs: week_start_str(*args, **kwargs),
    fmt_dt=lambda *args, **kwargs: fmt_dt(*args, **kwargs),
    case_local_date=lambda *args, **kwargs: case_local_date(*args, **kwargs),
    fmt_secs=lambda *args, **kwargs: fmt_secs(*args, **kwargs),
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    is_history_test_case=lambda *args, **kwargs: is_history_test_case(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    _request_issue_categories=lambda *args, **kwargs: _request_issue_categories(*args, **kwargs),
    serialize_case=lambda *args, **kwargs: serialize_case(*args, **kwargs),
    _load_role_permissions=lambda *args, **kwargs: _load_role_permissions(*args, **kwargs),
    _website_role=lambda *args, **kwargs: _website_role(*args, **kwargs),
    _current_allowed_pages=lambda *args, **kwargs: _current_allowed_pages(*args, **kwargs),
    _current_viewer_role=lambda *args, **kwargs: _current_viewer_role(*args, **kwargs),
    index=lambda *args, **kwargs: index(*args, **kwargs),
    _cf_ai=lambda *args, **kwargs: _cf_ai(*args, **kwargs),
    _ki_case_id=lambda *args, **kwargs: _ki_case_id(*args, **kwargs),
    build_kurtex_intelligence=lambda *args, **kwargs: build_kurtex_intelligence(*args, **kwargs),
    _home_case_attention=lambda *args, **kwargs: _home_case_attention(*args, **kwargs),
    BOT_TOKEN=BOT_TOKEN,
)

from api.routes.agents import register_agents
(
    api_agent,
    api_agents,
    _AVATAR_CACHE,
    _AVATAR_TTL_OK,
    _AVATAR_TTL_MISS,
    api_telegram_avatar,
    api_favicon,
    api_my_profile,
    api_agent_cases_fast,
) = register_agents(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    _duplicate_user_names=lambda *args, **kwargs: _duplicate_user_names(*args, **kwargs),
    matches_agent=lambda *args, **kwargs: matches_agent(*args, **kwargs),
    today_str=lambda *args, **kwargs: today_str(*args, **kwargs),
    week_start_str=lambda *args, **kwargs: week_start_str(*args, **kwargs),
    month_start_str=lambda *args, **kwargs: month_start_str(*args, **kwargs),
    norm_uname=lambda *args, **kwargs: norm_uname(*args, **kwargs),
    case_local_date=lambda *args, **kwargs: case_local_date(*args, **kwargs),
    fmt_secs=lambda *args, **kwargs: fmt_secs(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    serialize_case=lambda *args, **kwargs: serialize_case(*args, **kwargs),
    _website_role=lambda *args, **kwargs: _website_role(*args, **kwargs),
    _current_allowed_pages=lambda *args, **kwargs: _current_allowed_pages(*args, **kwargs),
    BOT_TOKEN=BOT_TOKEN,
)

from api.routes.fleet import register_fleet
(
    api_unit,
    api_issue_search,
    _FLEET_CACHE,
    api_fleet,
    _TRENDS_CACHE,
    _COMPARISON_CACHE,
    api_trends,
    api_comparison,
    api_fleet_intelligence,
    _case_search_text,
    _terms,
    api_recurring_problems,
    api_similar_cases,
    api_part_cases,
) = register_fleet(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    fmt_dt=lambda *args, **kwargs: fmt_dt(*args, **kwargs),
    case_local_date=lambda *args, **kwargs: case_local_date(*args, **kwargs),
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    serialize_case=lambda *args, **kwargs: serialize_case(*args, **kwargs),
)

from api.routes.telegram_report import register_telegram_report
(
    _verify_webapp_init_data,
    _miniapp_user,
    _report_markdown,
    telegram_report_app,
    telegram_report_case,
    telegram_report_submit,
) = register_telegram_report(
    app=app,
    logger=logger,
    load_cases=lambda *args, **kwargs: load_cases(*args, **kwargs),
    BOT_TOKEN=BOT_TOKEN,
)

from api.lifecycle import register_lifecycle
(
    stop_api_server,
    _learning_sync_worker,
    run_api_server,
    start_api_thread,
) = register_lifecycle(
    app=app,
    logger=logger,
    data_dir=lambda: DATA_DIR,
    chat_storage=lambda: chat_store,
    learning_storage=lambda: learning_store,
    fleet_knowledge_storage=lambda: fleet_knowledge_store,
    is_testing=lambda *args, **kwargs: is_testing(*args, **kwargs),
    API_PORT=API_PORT,
    RUNTIME_SETTINGS=RUNTIME_SETTINGS,
    case_snapshot=case_snapshot,
)

from api.routes.notifications import register_notification_routes
from backend.domains.notifications import NotificationService
from backend.database.repositories.notifications import NotificationRepository

_notification_service = NotificationService(NotificationRepository(kurtex_db, DATA_DIR), logger)
(_read_notifications, _write_notifications, _notify_user, api_notifications,
 api_notifications_delete_all, api_notification_delete, api_notification_seen,
 api_notifications_seen_all) = register_notification_routes(
    app, service=_notification_service, user_key=lambda: _ai_user_key(),
    is_trainer=lambda: _ai_is_trainer(), csrf_error=lambda: _feedback_csrf_error(),
)


from backend.domains.reporting import (
    compute_report_data as _report_domain_compute,
    _clean_report_str, _pdf_esc, _build_deterministic_report_narrative,
)
from api.routes.reports import register_report_routes

def _compute_report_data(period="today", date_from="", date_to=""):
    return _report_domain_compute(
        period, date_from, date_to, load_cases=load_cases, today_str=today_str,
        week_start_str=week_start_str, month_start_str=month_start_str,
        valid_date=valid_date, case_local_date=case_local_date, top_units_for=top_units_for,
        fmt_secs=fmt_secs, serialize_case=serialize_case,
    )

(api_report, api_report_ai_draft, api_report_pdf, api_export) = register_report_routes(
    app, compute_report_data=lambda *args, **kwargs: _compute_report_data(*args, **kwargs),
    load_cases=lambda: load_cases(), csv_cell=csv_cell,
    ai_enabled=lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN),
    ai_call=lambda *args, **kwargs: _cf_ai(*args, **kwargs), logger=logger,
)


import sys as _sys
from api.routes.workspace_board import register_workspace_routes as _register_workspace_routes
_register_workspace_routes(_sys.modules[__name__])

register_learning_routes(app,learning_store,chat_store,_ai_user_key,_ai_is_trainer,lambda: load_cases(),is_testing,ai_serialized)


# в”Ђв”Ђ Shifts management & operational bot APIs в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ

from api.routes.operations import register_operations_routes

(api_shifts, api_shift_item, api_shift_user_assignments,
 api_shifts_on_duty, api_bot_health) = register_operations_routes(
    app, website_role=_website_role, load_role_permissions=_load_role_permissions,
    data_dir=DATA_DIR,
)


from api.routes.support import register_support_routes
(_feedback_actor,
 _feedback_thread_access,
 _feedback_csrf_error,
 api_dashboard_support_insights,
 api_dashboard_release_notes,
 api_support_private_notes,
 api_support_private_note_update,
 api_support_private_note_file,
 api_bot_feedback_mine,
 api_bot_feedback_messages,
 api_bot_feedback_media,
 api_bot_feedback_list,
 api_bot_feedback_item) = register_support_routes(
    app, website_role=lambda role: _website_role(role),
    current_allowed_pages=lambda: _current_allowed_pages(), data_dir=DATA_DIR,
    bot_token=BOT_TOKEN, ai_enabled=lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN),
    ai_call=lambda *args, **kwargs: _cf_ai(*args, **kwargs), logger=logger,
)


from api.routes.catalog import register_catalog_routes
(_smart_lists_actor, api_smart_lists, api_smart_list, api_smart_list_entries,
 api_smart_lists_history, api_smart_lists_bulk, api_parts_catalog) = register_catalog_routes(
    app, website_role=_website_role, load_role_permissions=_load_role_permissions, logger=logger,
)


