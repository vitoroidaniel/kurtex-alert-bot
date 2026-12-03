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
from backend.database.repositories.ai_chats import ChatStore
from backend.database.repositories.ai_learning import LearningStore
from api.routes.learning import register_learning_routes
from backend.database.repositories.fleet_knowledge import FleetKnowledgeStore
from backend.ai.research import search_research
from backend.ai.media import process_video, transcribe_audio, transcribe_audio_with_metadata, MAX_VIDEO_BYTES
from backend.ai.intent import response_policy, retrieval_query as multilingual_retrieval_query, classify_task, needs_web_search, is_out_of_scope_query, out_of_scope_refusal, TASK_WORDS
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
from backend.domains.reporting import (
    compute_report_data as _report_domain_compute,
    _clean_report_str, _pdf_esc, _build_deterministic_report_narrative,
)
from backend.domains.case_serialization import register_case_serialization
from api.routes.authorization import register_authorization
from api.routes.auth import register_auth
from api.routes.preferences import register_preferences
from backend.ai.provider import register_provider
from backend.ai.case_analytics import register_ai_analytics
from backend.ai.retrieval import register_ai_retrieval
from backend.ai.fast_answers import register_ai_fast_answers
from api.routes.knowledge import register_knowledge
from backend.ai.media import register_ai_media
from api.routes.ai_chats import register_ai_chats
from api.routes.ai_assistant import register_ai_assistant
from api.routes.developer import register_developer
from api.routes.part_search import register_part_search
from api.routes.analytics import register_analytics
from api.routes.intelligence import register_intelligence
from api.routes.cases import register_cases
from api.routes.agents import register_agents
from api.routes.fleet import register_fleet
from api.routes.telegram_report import register_telegram_report
from api.lifecycle import register_lifecycle
from api.routes.notifications import register_notification_routes
from backend.domains.notifications import NotificationService
from backend.database.repositories.notifications import NotificationRepository
from api.routes.reports import register_report_routes
import sys as _sys
from api.routes.workspace_board import register_workspace_routes as _register_workspace_routes
from api.routes.operations import register_operations_routes
from api.routes.support import register_support_routes
from api.routes.catalog import register_catalog_routes
from types import SimpleNamespace
import sys


def create_context(settings=None, *, context=None):
    """Compose an independent Flask application and its runtime dependencies.

    The optional context exists solely for the legacy module entry point.
    New applications receive a fresh context, caches, locks and route registry.
    """
    ctx = context if context is not None else SimpleNamespace()
    ctx.logger = logger
    ctx.valid_date = valid_date
    ctx._duplicate_user_names = _duplicate_user_names
    ctx.matches_agent = matches_agent
    ctx.top_units_for = top_units_for
    ctx.csv_cell = csv_cell
    ctx.CHI_TZ = CHI_TZ
    ctx.today_str = today_str
    ctx.week_start_str = week_start_str
    ctx.month_start_str = month_start_str
    ctx.fmt_dt = fmt_dt
    ctx.norm_uname = norm_uname
    ctx.case_local_date = case_local_date
    ctx.fmt_secs = fmt_secs
    ctx.is_testing = is_testing
    ctx.is_history_test_case = is_history_test_case
    ctx.build_phrase_pattern = build_phrase_pattern
    ctx.TESTING_GROUPS = TESTING_GROUPS
    ctx._TEST_GROUP_RE = _TEST_GROUP_RE
    ctx.is_auto_test_report = is_auto_test_report
    ctx.is_test_group_name = is_test_group_name
    ctx._report_domain_compute = _report_domain_compute
    ctx._clean_report_str = _clean_report_str
    ctx._pdf_esc = _pdf_esc
    ctx._build_deterministic_report_narrative = _build_deterministic_report_narrative
    ctx.RUNTIME_SETTINGS = settings or RuntimeSettings.from_env()
    install_postgres_guard(ctx.RUNTIME_SETTINGS)
    ctx.DATA_DIR = ctx.RUNTIME_SETTINGS.data_dir
    ctx.DATA_DIR.mkdir(parents=True, exist_ok=True)

    def _api_session_secret() -> str:
        env_secret = (os.getenv("API_SESSION_SECRET", "") or os.getenv("DASHBOARD_SECRET", "")).strip()
        if env_secret:
            return env_secret
        secret_file = ctx.DATA_DIR / "dashboard_secret"  # Existing deployments must retain their signing key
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

    ctx._api_session_secret = _api_session_secret

    ctx.app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"),
                static_folder=str(Path(__file__).resolve().parents[1] / "static"))
    ctx.app.secret_key = ctx._api_session_secret()
    ctx.sock = Sock(ctx.app)
    ctx.app.config["MAX_CONTENT_LENGTH"] = 82 * 1024 * 1024
    ctx.web_login_complete = register_web_sso(ctx.app, ctx.DATA_DIR, lambda: ctx._current_allowed_pages())
    ctx.chat_store = ChatStore(ctx.DATA_DIR)
    ctx.learning_store = LearningStore(ctx.DATA_DIR / "ai_learning.sqlite3")
    ctx.fleet_knowledge_store = FleetKnowledgeStore(ctx.DATA_DIR / "fleet_knowledge.sqlite3")
    ctx._ai_user_locks = [Lock() for _ in range(64)]

    def ai_serialized(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not session.get("user"):
                return jsonify({"error":"unauthorized"}),401
            if request.method in ("GET","HEAD"):
                return fn(*args, **kwargs)
            lock = ctx._ai_user_locks[int(hashlib.sha256(ctx._ai_user_key().encode()).hexdigest(),16) % 64]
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

    ctx.ai_serialized = ai_serialized

    # Persistent browser sign-in is bounded by the backend's signed-cookie lifetime.
    # The browser cookie can outlive a tab, but a 30-day-old signature is rejected.
    ctx.app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=True, PERMANENT_SESSION_LIFETIME=timedelta(days=30))
    ctx.BOT_TOKEN      = os.getenv("BOT_TOKEN", "")
    ctx.API_PORT = ctx.RUNTIME_SETTINGS.port


    ctx.case_snapshot = CaseSnapshot()

    def load_cases():
        cases, stale = ctx.case_snapshot.read(ctx.DATA_DIR / "cases.json")
        if has_app_context():
            g.case_data_stale = stale
        return cases


    ctx.load_cases = load_cases

    ctx._DEFAULT_LOAD_CASES = ctx.load_cases

    @ctx.app.after_request
    def api_headers(response):
        if not request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if getattr(g, "case_data_stale", False):
            response.headers["X-Case-Data-Stale"] = "true"
        return response

    ctx.api_headers = api_headers

    @ctx.app.errorhandler(DataUnavailable)
    def data_unavailable(error):
        return jsonify({"error": str(error)}), 503

    ctx.data_unavailable = data_unavailable

    register_runtime(ctx.app, ctx.RUNTIME_SETTINGS)




    ctx.AI_KNOWLEDGE_FILE = ctx.DATA_DIR / "ai_maintenance_knowledge.json"
    ctx.AI_CHAT_FILE = ctx.DATA_DIR / "ai_chats.json"
    ctx.KI_STATE_FILE = ctx.DATA_DIR / "kurtex_intelligence_state.json"
    ctx._ISSUE_SUMMARY_FILE = ctx.DATA_DIR / "issue_summaries.json"
    ctx.KNOWLEDGE_FILE = ctx.DATA_DIR / "knowledge_notes.json"

    (
        ctx._request_issue_categories,
        ctx._resolve_case_category,
        ctx.serialize_case,
    ) = register_case_serialization(
        _workspace_can_move=lambda *args, **kwargs: ctx._workspace_can_move(*args, **kwargs),
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        fmt_dt=lambda *args, **kwargs: ctx.fmt_dt(*args, **kwargs),
        case_local_date=lambda *args, **kwargs: ctx.case_local_date(*args, **kwargs),
        fmt_secs=lambda *args, **kwargs: ctx.fmt_secs(*args, **kwargs),
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
    )

    (
        ctx.ROLE_PERMISSION_DEFAULTS,
        ctx.ROLE_PERMISSION_PAGES,
        ctx._load_role_permissions,
        ctx._save_role_permissions,
        ctx._website_role,
        ctx._current_allowed_pages,
        ctx._users_manager_only,
        ctx.api_developer_permissions,
        ctx._developer_only,
        ctx._current_viewer_role,
    ) = register_authorization(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
    )

    (
        ctx.verify_telegram_login,
        ctx.get_bot_username,
        ctx._remembered_web_accounts,
        ctx._web_remember_grants,
        ctx._write_web_remember_grants,
        ctx._update_web_remember_grants,
        ctx._finish_web_login,
        ctx._write_remembered_web_accounts,
        ctx._web_login_csrf_valid,
        ctx.telegram_auth,
        ctx.account_code_login,
        ctx.remembered_account_login,
        ctx.forget_accounts,
        ctx.forget_account,
        ctx.logout,
        ctx.login,
        ctx.index,
    ) = register_auth(
        app=ctx.app,
        data_dir=lambda: ctx.DATA_DIR,
        web_login_complete=lambda *args, **kwargs: ctx.web_login_complete(*args, **kwargs),
        BOT_TOKEN=ctx.BOT_TOKEN,
    )

    (
        ctx.api_overview_preferences,
        ctx._INTERFACE_BOOL_FIELDS,
        ctx._INTERFACE_PAGES,
        ctx.api_interface_preferences,
        ctx.api_home_grid_preferences,
    ) = register_preferences(
        app=ctx.app,
    )

    (
        ctx.CLOUDFLARE_ACCOUNT_ID,
        ctx.CLOUDFLARE_API_TOKEN,
        ctx.KURTEX_AI_MODEL,
        ctx.KURTEX_AI_SYSTEM,
        ctx._ai_explicit_similar_case_request,
        ctx._ai_visual_description_request,
        ctx.KURTEX_AI_FAST_TEXT_MODEL,
        ctx._cf_ai_prepare,
        ctx._extract_cf_text,
        ctx._cf_ai,
        ctx._cf_ai_stream,
    ) = register_provider(
        logger=ctx.logger,
    )

    (
        ctx._sanitize_md_text,
        ctx._clean_ai_issue_text,
        ctx._clean_ai_notes_text,
        ctx._is_fleet_recent_candidate,
        ctx._ai_case_record,
        ctx._parse_case_amount_usd,
        ctx._compute_ai_fleet_analytics,
        ctx._ai_problem_family,
        ctx._ai_case_search_text,
        ctx._ai_relevant_cases,
        ctx._ai_similar_case_cards,
    ) = register_ai_analytics(
        fmt_dt=lambda *args, **kwargs: ctx.fmt_dt(*args, **kwargs),
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        is_history_test_case=lambda *args, **kwargs: ctx.is_history_test_case(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        _ai_clip=lambda *args, **kwargs: ctx._ai_clip(*args, **kwargs),
    )

    (
        ctx._ai_clip,
        ctx._EXPLICIT_UNIT_RE,
        ctx._NEGATED_UNIT_RE,
        ctx._FLEET_SCOPE_RESET_RE,
        ctx._UNIT_PRONOUN_REF_RE,
        ctx._GENERAL_FLEET_LIST_RE,
        ctx._UNIT_STOP_WORDS,
        ctx._extract_excluded_unit,
        ctx._extract_unit_from_text,
        ctx._resolve_conversational_context,
        ctx._ai_context,
    ) = register_ai_retrieval(
        learning_storage=lambda: ctx.learning_store,
        fleet_knowledge_storage=lambda: ctx.fleet_knowledge_store,
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        is_history_test_case=lambda *args, **kwargs: ctx.is_history_test_case(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        _ai_case_record=lambda *args, **kwargs: ctx._ai_case_record(*args, **kwargs),
        _compute_ai_fleet_analytics=lambda *args, **kwargs: ctx._compute_ai_fleet_analytics(*args, **kwargs),
        _ai_relevant_cases=lambda *args, **kwargs: ctx._ai_relevant_cases(*args, **kwargs),
        _ai_knowledge_matches=lambda *args, **kwargs: ctx._ai_knowledge_matches(*args, **kwargs),
        _read_knowledge=lambda *args, **kwargs: ctx._read_knowledge(*args, **kwargs),
    )

    (
        ctx._HOWTO_DIAGNOSTIC_RE,
        ctx._MOST_RECENT_FOLLOWUP_RE,
        ctx._CASE_LIST_INTENT_RE,
        ctx._extract_requested_case_count,
        ctx._format_fast_case_bullet,
        ctx._FAST_GREETING_RE,
        ctx._ANALYTICS_DEEP_LLM_RE,
        ctx._COST_THRESHOLD_RE,
        ctx._try_fast_analytics_answer,
        ctx._BOARD_SUMMARY_QUERY_RE,
        ctx._strip_live_board_context,
        ctx._try_fast_board_summary_answer,
        ctx._ai_live_board_cases,
        ctx._ai_board_answer,
        ctx._try_fast_case_query_answer,
        ctx._read_ai_parts_manual,
        ctx._ai_parts_matches,
    ) = register_ai_fast_answers(
        logger=ctx.logger,
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        is_history_test_case=lambda *args, **kwargs: ctx.is_history_test_case(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        _sanitize_md_text=lambda *args, **kwargs: ctx._sanitize_md_text(*args, **kwargs),
        _is_fleet_recent_candidate=lambda *args, **kwargs: ctx._is_fleet_recent_candidate(*args, **kwargs),
        _ai_case_record=lambda *args, **kwargs: ctx._ai_case_record(*args, **kwargs),
        _parse_case_amount_usd=lambda *args, **kwargs: ctx._parse_case_amount_usd(*args, **kwargs),
        _compute_ai_fleet_analytics=lambda *args, **kwargs: ctx._compute_ai_fleet_analytics(*args, **kwargs),
        _ai_relevant_cases=lambda *args, **kwargs: ctx._ai_relevant_cases(*args, **kwargs),
        _ai_clip=lambda *args, **kwargs: ctx._ai_clip(*args, **kwargs),
        _extract_excluded_unit=lambda *args, **kwargs: ctx._extract_excluded_unit(*args, **kwargs),
        _resolve_conversational_context=lambda *args, **kwargs: ctx._resolve_conversational_context(*args, **kwargs),
        _maintenance_tokens=lambda *args, **kwargs: ctx._maintenance_tokens(*args, **kwargs),
        _NEGATED_UNIT_RE=ctx._NEGATED_UNIT_RE,
    )

    (
        ctx._ai_knowledge_write_lock,
        ctx._knowledge_serialized,
        ctx._ai_is_trainer,
        ctx._read_ai_knowledge,
        ctx._knowledge_original_path,
        ctx._save_knowledge_original,
        ctx.api_ai_knowledge_original,
        ctx._write_ai_knowledge,
        ctx._ai_chat_history_matches,
        ctx._ai_knowledge_matches,
        ctx.api_ai_knowledge,
        ctx.api_ai_knowledge_upload,
        ctx.api_ai_knowledge_delete,
        ctx.api_fleet_knowledge,
        ctx.api_fleet_knowledge_csv,
        ctx._read_knowledge,
        ctx._write_knowledge,
        ctx.api_knowledge_notes,
        ctx.api_knowledge_note_item,
    ) = register_knowledge(
        app=ctx.app,
        logger=ctx.logger,
        chat_storage=lambda: ctx.chat_store,
        fleet_knowledge_storage=lambda: ctx.fleet_knowledge_store,
        path_ai_knowledge_file=lambda: ctx.AI_KNOWLEDGE_FILE,
        path_knowledge_file=lambda: ctx.KNOWLEDGE_FILE,
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        _ai_clip=lambda *args, **kwargs: ctx._ai_clip(*args, **kwargs),
        _ai_user_key=lambda *args, **kwargs: ctx._ai_user_key(*args, **kwargs),
        _now_iso=lambda *args, **kwargs: ctx._now_iso(*args, **kwargs),
    )

    (
        ctx._extract_ai_chat_file,
    ) = register_ai_media(
        chat_storage=lambda: ctx.chat_store,
    )

    (
        ctx._ai_user_key,
        ctx._user_chats,
        ctx._save_user_chats,
        ctx._chat_title,
        ctx._now_iso,
        ctx.api_ai_chats,
        ctx.api_ai_chat_item,
        ctx.api_ai_knowledge_options,
        ctx.api_ai_chat_file,
        ctx.api_ai_chat_file_delete,
        ctx.api_ai_chat_context,
        ctx.api_ai_status,
        ctx._ai_web_search,
        ctx.api_video_transcript,
    ) = register_ai_chats(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        chat_storage=lambda: ctx.chat_store,
        ai_serialized=lambda *args, **kwargs: ctx.ai_serialized(*args, **kwargs),
        _strip_live_board_context=lambda *args, **kwargs: ctx._strip_live_board_context(*args, **kwargs),
        _ai_is_trainer=lambda *args, **kwargs: ctx._ai_is_trainer(*args, **kwargs),
        _read_ai_knowledge=lambda *args, **kwargs: ctx._read_ai_knowledge(*args, **kwargs),
        _extract_ai_chat_file=lambda *args, **kwargs: ctx._extract_ai_chat_file(*args, **kwargs),
        CLOUDFLARE_ACCOUNT_ID=ctx.CLOUDFLARE_ACCOUNT_ID,
        CLOUDFLARE_API_TOKEN=ctx.CLOUDFLARE_API_TOKEN,
        KURTEX_AI_MODEL=ctx.KURTEX_AI_MODEL,
    )

    (
        ctx._format_ai_context_block,
        ctx._build_ai_system_prompt,
        ctx._sse_frame,
        ctx._ai_max_tokens_for,
        ctx._finalize_ai_chat,
        ctx.api_ai_chat,
        ctx._maintenance_tokens,
        ctx._part_case_candidates,
        ctx.api_ai_related_cases,
        ctx.api_ai_test,
    ) = register_ai_assistant(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        chat_storage=lambda: ctx.chat_store,
        learning_storage=lambda: ctx.learning_store,
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        ai_serialized=lambda *args, **kwargs: ctx.ai_serialized(*args, **kwargs),
        _notify_user=lambda *args, **kwargs: ctx._notify_user(*args, **kwargs),
        serialize_case=lambda *args, **kwargs: ctx.serialize_case(*args, **kwargs),
        _current_allowed_pages=lambda *args, **kwargs: ctx._current_allowed_pages(*args, **kwargs),
        index=lambda *args, **kwargs: ctx.index(*args, **kwargs),
        _ai_explicit_similar_case_request=lambda *args, **kwargs: ctx._ai_explicit_similar_case_request(*args, **kwargs),
        _ai_visual_description_request=lambda *args, **kwargs: ctx._ai_visual_description_request(*args, **kwargs),
        _cf_ai=lambda *args, **kwargs: ctx._cf_ai(*args, **kwargs),
        _cf_ai_stream=lambda *args, **kwargs: ctx._cf_ai_stream(*args, **kwargs),
        _ai_case_record=lambda *args, **kwargs: ctx._ai_case_record(*args, **kwargs),
        _ai_similar_case_cards=lambda *args, **kwargs: ctx._ai_similar_case_cards(*args, **kwargs),
        _ai_clip=lambda *args, **kwargs: ctx._ai_clip(*args, **kwargs),
        _resolve_conversational_context=lambda *args, **kwargs: ctx._resolve_conversational_context(*args, **kwargs),
        _ai_context=lambda *args, **kwargs: ctx._ai_context(*args, **kwargs),
        _strip_live_board_context=lambda *args, **kwargs: ctx._strip_live_board_context(*args, **kwargs),
        _ai_live_board_cases=lambda *args, **kwargs: ctx._ai_live_board_cases(*args, **kwargs),
        _ai_board_answer=lambda *args, **kwargs: ctx._ai_board_answer(*args, **kwargs),
        _try_fast_case_query_answer=lambda *args, **kwargs: ctx._try_fast_case_query_answer(*args, **kwargs),
        _ai_parts_matches=lambda *args, **kwargs: ctx._ai_parts_matches(*args, **kwargs),
        _ai_is_trainer=lambda *args, **kwargs: ctx._ai_is_trainer(*args, **kwargs),
        _read_ai_knowledge=lambda *args, **kwargs: ctx._read_ai_knowledge(*args, **kwargs),
        _ai_user_key=lambda *args, **kwargs: ctx._ai_user_key(*args, **kwargs),
        _user_chats=lambda *args, **kwargs: ctx._user_chats(*args, **kwargs),
        _save_user_chats=lambda *args, **kwargs: ctx._save_user_chats(*args, **kwargs),
        _chat_title=lambda *args, **kwargs: ctx._chat_title(*args, **kwargs),
        _now_iso=lambda *args, **kwargs: ctx._now_iso(*args, **kwargs),
        _ai_web_search=lambda *args, **kwargs: ctx._ai_web_search(*args, **kwargs),
        CLOUDFLARE_ACCOUNT_ID=ctx.CLOUDFLARE_ACCOUNT_ID,
        CLOUDFLARE_API_TOKEN=ctx.CLOUDFLARE_API_TOKEN,
        KURTEX_AI_MODEL=ctx.KURTEX_AI_MODEL,
        KURTEX_AI_SYSTEM=ctx.KURTEX_AI_SYSTEM,
    )

    (
        ctx._DEV_SERVER_STARTED_AT,
        ctx.api_developer_phase2_status,
        ctx.api_developer_status,
        ctx.api_developer_test_telegram,
        ctx.api_developer_users,
        ctx.api_developer_user,
        ctx.api_developer_user_cases,
    ) = register_developer(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        today_str=lambda *args, **kwargs: ctx.today_str(*args, **kwargs),
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        serialize_case=lambda *args, **kwargs: ctx.serialize_case(*args, **kwargs),
        _website_role=lambda *args, **kwargs: ctx._website_role(*args, **kwargs),
        _users_manager_only=lambda *args, **kwargs: ctx._users_manager_only(*args, **kwargs),
        _developer_only=lambda *args, **kwargs: ctx._developer_only(*args, **kwargs),
        _current_viewer_role=lambda *args, **kwargs: ctx._current_viewer_role(*args, **kwargs),
        _read_ai_knowledge=lambda *args, **kwargs: ctx._read_ai_knowledge(*args, **kwargs),
        CLOUDFLARE_ACCOUNT_ID=ctx.CLOUDFLARE_ACCOUNT_ID,
        CLOUDFLARE_API_TOKEN=ctx.CLOUDFLARE_API_TOKEN,
        KURTEX_AI_MODEL=ctx.KURTEX_AI_MODEL,
        KURTEX_AI_FAST_TEXT_MODEL=ctx.KURTEX_AI_FAST_TEXT_MODEL,
        BOT_TOKEN=ctx.BOT_TOKEN,
    )

    (
        ctx._PART_IMAGE_CACHE,
        ctx._PART_IMAGE_CONTEXT,
        ctx._PART_IMAGE_BAD_WORDS,
        ctx._PART_IMAGE_GOOD_DOMAINS,
        ctx._part_tokens,
        ctx._serper_part_images,
        ctx.api_part_search,
        ctx.api_part_image,
    ) = register_part_search(
        app=ctx.app,
        logger=ctx.logger,
    )

    (
        ctx._stats_cache_lock,
        ctx._stats_cache,
        ctx.api_stats,
    ) = register_analytics(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        use_default_cases=lambda: ctx.load_cases is ctx._DEFAULT_LOAD_CASES,
        top_units_for=lambda *args, **kwargs: ctx.top_units_for(*args, **kwargs),
        today_str=lambda *args, **kwargs: ctx.today_str(*args, **kwargs),
        week_start_str=lambda *args, **kwargs: ctx.week_start_str(*args, **kwargs),
        month_start_str=lambda *args, **kwargs: ctx.month_start_str(*args, **kwargs),
        norm_uname=lambda *args, **kwargs: ctx.norm_uname(*args, **kwargs),
        case_local_date=lambda *args, **kwargs: ctx.case_local_date(*args, **kwargs),
        fmt_secs=lambda *args, **kwargs: ctx.fmt_secs(*args, **kwargs),
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
    )

    (
        ctx._ki_category,
        ctx._ki_date,
        ctx._ki_case_id,
        ctx.build_kurtex_intelligence,
        ctx._load_ki_state,
        ctx._save_ki_state,
        ctx.api_kurtex_intelligence,
        ctx.api_kurtex_intelligence_state,
        ctx._home_timestamp,
        ctx._home_case_active,
        ctx._home_case_attention,
        ctx.api_home_briefing,
        ctx._cached_home_briefing,
        ctx.api_home_agent_dashboard,
        ctx.api_home_notes,
        ctx.api_home_ai_summary,
    ) = register_intelligence(
        app=ctx.app,
        logger=ctx.logger,
        path_ki_state_file=lambda: ctx.KI_STATE_FILE,
        case_local_date=lambda *args, **kwargs: ctx.case_local_date(*args, **kwargs),
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        serialize_case=lambda *args, **kwargs: ctx.serialize_case(*args, **kwargs),
        _current_allowed_pages=lambda *args, **kwargs: ctx._current_allowed_pages(*args, **kwargs),
        _cf_ai=lambda *args, **kwargs: ctx._cf_ai(*args, **kwargs),
    )

    (
        ctx._case_intelligence_cache,
        ctx._case_intelligence_lock,
        ctx._cached_case_intelligence_tags,
        ctx.api_cases,
        ctx._case_telegram_media,
        ctx.api_workspace_telegram_media_delete,
        ctx.api_case_telegram_media,
        ctx._ISSUE_SUMMARY_CACHE,
        ctx._ISSUE_SUMMARY_LOCK,
        ctx._ISSUE_SUMMARY_MAX_WORDS,
        ctx._issue_summary_fallback,
        ctx._issue_summary_clean,
        ctx._issue_summary_load,
        ctx._issue_summary_for,
        ctx.api_case_summary,
        ctx._normalize_case_notes,
        ctx.api_case_detail,
    ) = register_cases(
        _workspace_actor=lambda *args, **kwargs: ctx._workspace_actor(*args, **kwargs),
        _workspace_actor_read=lambda *args, **kwargs: ctx._workspace_actor_read(*args, **kwargs),
        _workspace_can_move=lambda *args, **kwargs: ctx._workspace_can_move(*args, **kwargs),
        _workspace_can_manage=lambda *args, **kwargs: ctx._workspace_can_manage(*args, **kwargs),
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        path_issue_summary_file=lambda: ctx._ISSUE_SUMMARY_FILE,
        use_default_cases=lambda: ctx.load_cases is ctx._DEFAULT_LOAD_CASES,
        valid_date=lambda *args, **kwargs: ctx.valid_date(*args, **kwargs),
        today_str=lambda *args, **kwargs: ctx.today_str(*args, **kwargs),
        week_start_str=lambda *args, **kwargs: ctx.week_start_str(*args, **kwargs),
        fmt_dt=lambda *args, **kwargs: ctx.fmt_dt(*args, **kwargs),
        case_local_date=lambda *args, **kwargs: ctx.case_local_date(*args, **kwargs),
        fmt_secs=lambda *args, **kwargs: ctx.fmt_secs(*args, **kwargs),
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        is_history_test_case=lambda *args, **kwargs: ctx.is_history_test_case(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        _request_issue_categories=lambda *args, **kwargs: ctx._request_issue_categories(*args, **kwargs),
        serialize_case=lambda *args, **kwargs: ctx.serialize_case(*args, **kwargs),
        _load_role_permissions=lambda *args, **kwargs: ctx._load_role_permissions(*args, **kwargs),
        _website_role=lambda *args, **kwargs: ctx._website_role(*args, **kwargs),
        _current_allowed_pages=lambda *args, **kwargs: ctx._current_allowed_pages(*args, **kwargs),
        _current_viewer_role=lambda *args, **kwargs: ctx._current_viewer_role(*args, **kwargs),
        index=lambda *args, **kwargs: ctx.index(*args, **kwargs),
        _cf_ai=lambda *args, **kwargs: ctx._cf_ai(*args, **kwargs),
        _ki_case_id=lambda *args, **kwargs: ctx._ki_case_id(*args, **kwargs),
        build_kurtex_intelligence=lambda *args, **kwargs: ctx.build_kurtex_intelligence(*args, **kwargs),
        _home_case_attention=lambda *args, **kwargs: ctx._home_case_attention(*args, **kwargs),
        BOT_TOKEN=ctx.BOT_TOKEN,
    )

    (
        ctx.api_agent,
        ctx.api_agents,
        ctx._AVATAR_CACHE,
        ctx._AVATAR_TTL_OK,
        ctx._AVATAR_TTL_MISS,
        ctx.api_telegram_avatar,
        ctx.api_favicon,
        ctx.api_my_profile,
        ctx.api_agent_cases_fast,
    ) = register_agents(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        _duplicate_user_names=lambda *args, **kwargs: ctx._duplicate_user_names(*args, **kwargs),
        matches_agent=lambda *args, **kwargs: ctx.matches_agent(*args, **kwargs),
        today_str=lambda *args, **kwargs: ctx.today_str(*args, **kwargs),
        week_start_str=lambda *args, **kwargs: ctx.week_start_str(*args, **kwargs),
        month_start_str=lambda *args, **kwargs: ctx.month_start_str(*args, **kwargs),
        norm_uname=lambda *args, **kwargs: ctx.norm_uname(*args, **kwargs),
        case_local_date=lambda *args, **kwargs: ctx.case_local_date(*args, **kwargs),
        fmt_secs=lambda *args, **kwargs: ctx.fmt_secs(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        serialize_case=lambda *args, **kwargs: ctx.serialize_case(*args, **kwargs),
        _website_role=lambda *args, **kwargs: ctx._website_role(*args, **kwargs),
        _current_allowed_pages=lambda *args, **kwargs: ctx._current_allowed_pages(*args, **kwargs),
        BOT_TOKEN=ctx.BOT_TOKEN,
    )

    (
        ctx.api_unit,
        ctx.api_issue_search,
        ctx._FLEET_CACHE,
        ctx.api_fleet,
        ctx._TRENDS_CACHE,
        ctx._COMPARISON_CACHE,
        ctx.api_trends,
        ctx.api_comparison,
        ctx.api_fleet_intelligence,
        ctx._case_search_text,
        ctx._terms,
        ctx.api_recurring_problems,
        ctx.api_similar_cases,
        ctx.api_part_cases,
    ) = register_fleet(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        fmt_dt=lambda *args, **kwargs: ctx.fmt_dt(*args, **kwargs),
        case_local_date=lambda *args, **kwargs: ctx.case_local_date(*args, **kwargs),
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        serialize_case=lambda *args, **kwargs: ctx.serialize_case(*args, **kwargs),
    )

    (
        ctx._verify_webapp_init_data,
        ctx._miniapp_user,
        ctx._report_markdown,
        ctx.telegram_report_app,
        ctx.telegram_report_case,
        ctx.telegram_report_submit,
    ) = register_telegram_report(
        app=ctx.app,
        logger=ctx.logger,
        load_cases=lambda *args, **kwargs: ctx.load_cases(*args, **kwargs),
        BOT_TOKEN=ctx.BOT_TOKEN,
    )

    (
        ctx.stop_api_server,
        ctx._learning_sync_worker,
        ctx.run_api_server,
        ctx.start_api_thread,
    ) = register_lifecycle(
        app=ctx.app,
        logger=ctx.logger,
        data_dir=lambda: ctx.DATA_DIR,
        chat_storage=lambda: ctx.chat_store,
        learning_storage=lambda: ctx.learning_store,
        fleet_knowledge_storage=lambda: ctx.fleet_knowledge_store,
        is_testing=lambda *args, **kwargs: ctx.is_testing(*args, **kwargs),
        API_PORT=ctx.API_PORT,
        RUNTIME_SETTINGS=ctx.RUNTIME_SETTINGS,
        case_snapshot=ctx.case_snapshot,
    )


    ctx._notification_service = NotificationService(NotificationRepository(kurtex_db, ctx.DATA_DIR), ctx.logger)
    (ctx._read_notifications, ctx._write_notifications, ctx._notify_user, ctx.api_notifications,
     ctx.api_notifications_delete_all, ctx.api_notification_delete, ctx.api_notification_seen,
     ctx.api_notifications_seen_all) = register_notification_routes(
        ctx.app, service=ctx._notification_service, user_key=lambda: ctx._ai_user_key(),
        is_trainer=lambda: ctx._ai_is_trainer(), csrf_error=lambda: ctx._feedback_csrf_error(),
    )



    def _compute_report_data(period="today", date_from="", date_to=""):
        return ctx._report_domain_compute(
            period, date_from, date_to, load_cases=ctx.load_cases, today_str=ctx.today_str,
            week_start_str=ctx.week_start_str, month_start_str=ctx.month_start_str,
            valid_date=ctx.valid_date, case_local_date=ctx.case_local_date, top_units_for=ctx.top_units_for,
            fmt_secs=ctx.fmt_secs, serialize_case=ctx.serialize_case,
        )

    ctx._compute_report_data = _compute_report_data

    (ctx.api_report, ctx.api_report_ai_draft, ctx.api_report_pdf, ctx.api_export) = register_report_routes(
        ctx.app, compute_report_data=lambda *args, **kwargs: ctx._compute_report_data(*args, **kwargs),
        load_cases=lambda: ctx.load_cases(), csv_cell=ctx.csv_cell,
        ai_enabled=lambda: bool(ctx.CLOUDFLARE_ACCOUNT_ID and ctx.CLOUDFLARE_API_TOKEN),
        ai_call=lambda *args, **kwargs: ctx._cf_ai(*args, **kwargs), logger=ctx.logger,
    )


    _register_workspace_routes(ctx)

    register_learning_routes(ctx.app,ctx.learning_store,ctx.chat_store,ctx._ai_user_key,ctx._ai_is_trainer,lambda: ctx.load_cases(),ctx.is_testing,ctx.ai_serialized)


    # в”Ђв”Ђ Shifts management & operational bot APIs в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ


    (ctx.api_shifts, ctx.api_shift_item, ctx.api_shift_user_assignments,
     ctx.api_shifts_on_duty, ctx.api_bot_health) = register_operations_routes(
        ctx.app, website_role=ctx._website_role, load_role_permissions=ctx._load_role_permissions,
        data_dir=ctx.DATA_DIR,
    )


    (ctx._feedback_actor,
     ctx._feedback_thread_access,
     ctx._feedback_csrf_error,
     ctx.api_dashboard_support_insights,
     ctx.api_dashboard_release_notes,
     ctx.api_support_private_notes,
     ctx.api_support_private_note_update,
     ctx.api_support_private_note_file,
     ctx.api_bot_feedback_mine,
     ctx.api_bot_feedback_messages,
     ctx.api_bot_feedback_media,
     ctx.api_bot_feedback_list,
     ctx.api_bot_feedback_item) = register_support_routes(
        ctx.app, website_role=lambda role: ctx._website_role(role),
        current_allowed_pages=lambda: ctx._current_allowed_pages(), data_dir=ctx.DATA_DIR,
        bot_token=ctx.BOT_TOKEN, ai_enabled=lambda: bool(ctx.CLOUDFLARE_ACCOUNT_ID and ctx.CLOUDFLARE_API_TOKEN),
        ai_call=lambda *args, **kwargs: ctx._cf_ai(*args, **kwargs), logger=ctx.logger,
    )


    (ctx._smart_lists_actor, ctx.api_smart_lists, ctx.api_smart_list, ctx.api_smart_list_entries,
     ctx.api_smart_lists_history, ctx.api_smart_lists_bulk, ctx.api_parts_catalog) = register_catalog_routes(
        ctx.app, website_role=ctx._website_role, load_role_permissions=ctx._load_role_permissions, logger=ctx.logger,
    )



    ctx.app.extensions["kurtex_context"] = ctx
    return ctx


def create_app(settings=None):
    return create_context(settings).app


# Preserve existing module imports and monkeypatch contracts during transition.
create_context(context=sys.modules[__name__])
