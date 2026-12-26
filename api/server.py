"""
Kurtex Bot API service.
Case data, authentication, AI and reporting endpoints; no desktop/mobile application.
"""
import base64, csv, hashlib, hmac, io, json, logging, os, re, secrets, sys, time, urllib.parse, urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread, Lock
from functools import wraps, lru_cache
from backend.storage.runtime_engine import require_supported_storage

require_supported_storage()

from backend.ai.ai_chat_store import ChatStore, ChatConflict
from backend.ai.ai_learning import LearningStore
from backend.ai.ai_learning_routes import register_learning_routes
from backend.ai.fleet_knowledge import FleetKnowledgeStore
from backend.ai.ai_research import search_research
from backend.ai.ai_video import process_video, transcribe_audio, transcribe_audio_with_metadata, MAX_VIDEO_BYTES
from backend.ai import ai_settings
from backend.ai.maintenance_ai import tokens

from backend.core.app_time import CENTRAL_TZ, chicago_date_str, chicago_now, chicago_timestamp
from backend.web_sso import register_web_sso
from backend.core.case_snapshot import CaseSnapshot, DataUnavailable, normalize as normalize_case
from backend.storage import case_store, db as kurtex_db
from flask import Flask, g, has_app_context, has_request_context, jsonify, render_template, request, session, redirect, Response, send_file
try:
    from flask_sock import Sock
except ImportError:
    class Sock:
        def __init__(self, app):
            self.app = app
        def route(self, *_args, **_kwargs):
            return lambda fn: fn
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

# The website runs in a process of its own. Without this its warnings arrive without a level,
# and every reader of the logs takes them for errors.
if "gunicorn" in sys.modules and not logging.getLogger().handlers:
    logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.WARNING)
logger = logging.getLogger(__name__)
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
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
from backend.infrastructure.maintenance import register_api_gate
register_api_gate(app)
app.secret_key = _api_session_secret()
from backend.storage import web_security
web_security.initialize(DATA_DIR)

@app.before_request
def validate_registered_web_session():
    # PKCE exchange authenticates using a fresh one-use code; the prior
    # gateway cookie may legitimately have been revoked during switching.
    if request.path == "/api/web/exchange" and request.method == "POST":
        return None
    user = session.get("user")
    if not user:
        return None
    try:
        active = web_security.valid(DATA_DIR,user["id"],session.get("web_session_id"),require_browser_link=True)
    except Exception:
        return jsonify(error="Session verification unavailable."),503
    if not active:
        session.clear()
        if request.path.startswith("/api/"):
            return jsonify(error="Session expired or revoked. Sign in again."),401

sock = Sock(app)
app.config["MAX_CONTENT_LENGTH"] = 82 * 1024 * 1024
web_login_complete = register_web_sso(app, DATA_DIR, lambda: _current_allowed_pages())
chat_store = ChatStore(DATA_DIR)
learning_store = LearningStore(DATA_DIR / "ai_learning.sqlite3")
fleet_knowledge_store = FleetKnowledgeStore(DATA_DIR / "fleet_knowledge.sqlite3")
_ai_user_locks = [Lock() for _ in range(64)]

def _ai_user_lock():
    """Held only while a person's saved chats are changed, never while a model writes."""
    return _ai_user_locks[int(hashlib.sha256(_ai_user_key().encode()).hexdigest(),16) % 64]


def ai_serialized(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            return jsonify({"error":"unauthorized"}),401
        if request.method in ("GET","HEAD"):
            return fn(*args, **kwargs)
        lock = _ai_user_lock()
        if not lock.acquire(timeout=10):
            return jsonify({"error":"A chat operation is still running. Please wait before retrying."}),409
        handed_to_stream = False
        try:
            res = fn(*args, **kwargs)
            if isinstance(res, Response) and res.is_streamed:
                inner = res.response
                release_guard = Lock()
                released = False

                def release_once():
                    nonlocal released
                    with release_guard:
                        if not released:
                            released = True
                            lock.release()

                def _guarded():
                    try:
                        for chunk in inner:
                            yield chunk
                    finally:
                        try:
                            close = getattr(inner, "close", None)
                            if close:
                                close()
                        finally:
                            release_once()

                def close_response():
                    try:
                        close = getattr(inner, "close", None)
                        if close:
                            close()
                    finally:
                        release_once()

                res.response = _guarded()
                res.call_on_close(close_response)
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
API_PORT = int(os.getenv("PORT") or os.getenv("API_PORT") or os.getenv("DASHBOARD_PORT", "8080"))


def verify_telegram_login(data):
    if not BOT_TOKEN:
        return False
    check_hash = data.get("hash", "")
    try:
        age = time.time() - int(data.get("auth_date", 0))
        if int(data.get("id", 0)) <= 0 or not 0 <= age <= 86400:
            return False
    except (ValueError, TypeError, OverflowError):
        return False
    if not isinstance(check_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", check_hash):
        return False
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()) if k != "hash")
    secret = hashlib.sha256(BOT_TOKEN.encode()).digest()
    computed = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, check_hash)


def get_bot_username():
    return os.getenv("BOT_USERNAME", "")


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

@app.before_request
def _start_dashboard_timer():
    if request.path in ("/api/home/briefing", "/api/cases"):
        g.kurtex_dashboard_started = time.perf_counter()


@app.after_request
def _dashboard_server_timing(response):
    started = getattr(g, "kurtex_dashboard_started", None)
    if started is not None:
        duration_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        response.headers["Server-Timing"] = f"kurtex;dur={duration_ms:.1f}"
    return response


from backend.core.app_time import valid_date

def _duplicate_user_names(users=None):
    if users is None:
        try:
            from backend.storage.user_store import get_all_user_dicts
            users = get_all_user_dicts()
        except Exception:
            users = []
    counts = Counter(
        (u.get("name") or u.get("first_name") or "").strip().casefold()
        for u in (users or [])
        if (u.get("name") or u.get("first_name") or "").strip()
    )
    return {k for k, v in counts.items() if v > 1}


def _agent_roster():
    """The team list of this request, for agent_person."""
    from backend.core.agent_identity import agent_roster
    try:
        if has_request_context() and "agent_roster" in g: return g.agent_roster
        from backend.storage.user_store import get_all_user_dicts
        users = get_all_user_dicts()
    except Exception:
        logger.exception("Team list unavailable, names are shown as saved")
        users = []
    roster = agent_roster(users)
    if has_request_context(): g.agent_roster = roster
    return roster


def agent_person(case, roster=None):
    """(key, id, name) of who has the case, by account and not by the saved Telegram name."""
    from backend.core.agent_identity import agent_person as person
    return person(case, roster or _agent_roster())


from backend.core.agent_identity import matches_agent
from api.routes.reports import top_units_for

def csv_cell(value):
    text = str(value or "")
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


CHI_TZ = CENTRAL_TZ

def today_str():
    return chicago_now().date().isoformat()

def week_start_str():
    now = chicago_now()
    return (now - timedelta(days=now.weekday())).date().isoformat()

def month_start_str():
    return chicago_now().date().replace(day=1).isoformat()

def fmt_dt(iso):
    if not iso: return "вЂ”"
    try:
        dt = chicago_timestamp(iso)
        return dt.strftime("%b %d %H:%M") if dt else "вЂ”"
    except: return str(iso)[:16]

def norm_uname(u):
    """Normalize a Telegram username for comparison: strip whitespace, leading '@', lowercase."""
    return (u or "").strip().lstrip("@").lower()

def case_local_date(c):
    """The case's opened_at date, converted to America/Chicago (naive timestamps are assumed UTC)."""
    iso = c.get("opened_at") if isinstance(c, dict) else c
    if not iso: return ""
    return chicago_date_str(iso) or (iso or "")[:10]

def fmt_secs(secs):
    if secs is None: return "вЂ”"
    secs = int(secs)
    if secs < 60: return f"{secs}s"
    if secs < 3600: return f"{secs//60}m {secs%60}s"
    return f"{secs//3600}h {(secs%3600)//60}m"

from backend.core.test_case_rules import (
    TESTING_GROUPS,
    _TEST_GROUP_RE,
    is_history_test_case,
    is_test_group_name,
    is_testing,
)


def build_phrase_pattern(q):
    """Compile a case-insensitive, whole-word/phrase regex for exact keyword matching.
    'air' won't match inside 'repair'; 'oil leak' matches only as a contiguous phrase."""
    tokens = [re.escape(t) for t in re.split(r"\s+", (q or "").strip()) if t]
    if not tokens:
        return None
    return re.compile(r"\b" + r"\s+".join(tokens) + r"\b", re.IGNORECASE)

def _request_issue_categories():
    from backend.storage.board_order import DEFAULT_ISSUE_CATEGORIES, read_issue_categories
    if has_app_context():
        cached = getattr(g, "_cached_issue_categories", None)
        if cached is not None:
            return cached
        try:
            cats = read_issue_categories(DATA_DIR)
        except Exception:
            cats = list(DEFAULT_ISSUE_CATEGORIES)
        g._cached_issue_categories = cats
        return cats
    try:
        return read_issue_categories(DATA_DIR)
    except Exception:
        return list(DEFAULT_ISSUE_CATEGORIES)


def _request_expense_types():
    from backend.storage.board_order import DEFAULT_EXPENSE_TYPES, read_expense_types
    if has_app_context():
        cached = getattr(g, "_cached_expense_types", None)
        if cached is not None:
            return cached
        try:
            types = read_expense_types(DATA_DIR)
        except Exception:
            types = list(DEFAULT_EXPENSE_TYPES)
        g._cached_expense_types = types
        return types
    try:
        return read_expense_types(DATA_DIR)
    except Exception:
        return list(DEFAULT_EXPENSE_TYPES)


def _resolve_case_category(c):
    from backend.storage.board_order import infer_issue_category
    raw_cat = str(c.get("issue_category") or "").strip()
    raw_src = str(c.get("issue_category_source") or "").strip().lower()
    if raw_cat:
        return raw_cat, (raw_src if raw_src in ("ai", "manual") else "manual")
    try:
        inferred = infer_issue_category(c, _request_issue_categories())
    except Exception:
        inferred = ""
    return inferred, ("ai" if inferred else "")


from backend.core.case_presentation import serialize_case as _serialize_case

def serialize_case(c):
    return _serialize_case(c,resolve_category=_resolve_case_category,
                           can_reassign=lambda case: _workspace_can_move(case,session.get("user") or {}) if session.get("user") else False,
                           logger=logger, agent_person=agent_person)


# в”Ђв”Ђ Kurtex AI / Cloudflare Workers AI в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
KURTEX_AI_MODEL=os.getenv("KURTEX_AI_MODEL","@cf/meta/llama-4-scout-17b-16e-instruct").strip()


KURTEX_AI_FAST_TEXT_MODEL = os.getenv("KURTEX_AI_FAST_TEXT_MODEL", "@cf/meta/llama-3.1-8b-instruct-fast").strip()
# Writes the chat answers. The two models above step in when it is unavailable.
KURTEX_AI_CHAT_MODEL = os.getenv("KURTEX_AI_CHAT_MODEL", "@cf/openai/gpt-oss-120b").strip()
# Writes better Romanian, Russian and Spanish.
KURTEX_AI_LANGUAGE_MODEL = os.getenv("KURTEX_AI_LANGUAGE_MODEL", "@cf/google/gemma-4-26b-a4b-it").strip()

from backend.ai.workers_ai_client import WorkersAI

def _workers_ai_client():
    return WorkersAI(CLOUDFLARE_ACCOUNT_ID,CLOUDFLARE_API_TOKEN,KURTEX_AI_MODEL,KURTEX_AI_FAST_TEXT_MODEL,KURTEX_AI_CHAT_MODEL,KURTEX_AI_LANGUAGE_MODEL)

def _cf_ai_prepare(*args,**kwargs):
    return _workers_ai_client()._cf_ai_prepare(*args,**kwargs)

def _cf_models(image_inputs, strong):
    return _workers_ai_client().models(image_inputs, strong)

def _extract_cf_text(value):
    return _workers_ai_client()._extract_cf_text(value)

def _cf_ai(*args,**kwargs):
    return _workers_ai_client()._cf_ai(*args,**kwargs)

def _cf_ai_stream(*args,**kwargs):
    return _workers_ai_client()._cf_ai_stream(*args,**kwargs)


# General mechanical troubleshooting reference, separate from exact part identities.
# The bundled legacy source is imported once. SQLite is authoritative thereafter.
# Not in data/: on the server the storage volume covers that folder.
AI_PARTS_FILE = Path(__file__).resolve().parents[1] / "backend" / "ai" / "parts_manual_ai.json"

def _read_ai_parts_manual():
    from backend.storage.document_state import DocumentState
    try:
        return DocumentState(DATA_DIR, "mechanical-reference", AI_PARTS_FILE, list, required_source=True).read()
    except Exception:
        logger.exception("Mechanical reference database unavailable")
        return []


def _read_notifications():
    try:
        with kurtex_db.read_conn(DATA_DIR) as conn:
            rows = conn.execute("SELECT data_json FROM notifications ORDER BY created_at DESC LIMIT 1000").fetchall()
        return [json.loads(r["data_json"]) for r in rows]
    except Exception as e:
        logger.warning("Notification read failed: %s", e)
        return []

def _write_notifications(items):
    trimmed = list(items)[-1000:]
    with kurtex_db.write_tx(DATA_DIR) as conn:
        conn.execute("DELETE FROM notifications")
        for item in trimmed:
            if isinstance(item, dict) and item.get("id"):
                conn.execute(
                    "INSERT INTO notifications(id, user_key, created_at, seen, data_json) VALUES(?,?,?,?,?)",
                    (
                        str(item["id"]),
                        str(item.get("user") or "user"),
                        str(item.get("created_at") or ""),
                        1 if item.get("seen") else 0,
                        json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                    ),
                )

def _notify_user(kind,title,message,severity="info"):
    from backend.storage.user_notifications import notify
    notify(_ai_user_key(), kind, title, message, severity, data_dir=DATA_DIR)


from api.routes.notifications import register as _register_notifications
api_notifications, api_notification_seen, api_notifications_seen_all = _register_notifications(app, DATA_DIR, lambda: _ai_user_key(), lambda: _ai_is_trainer())

AI_KNOWLEDGE_FILE = DATA_DIR / "ai_maintenance_knowledge.json"
from backend.ai.knowledge_index import KnowledgeIndex, fingerprint, possible_conflicts
knowledge_index = KnowledgeIndex(DATA_DIR / "ai_knowledge_index.sqlite3")
knowledge_write_lock = Lock()

def _ai_is_trainer():
    user=session.get("user") or {}
    return isinstance(user,dict) and user.get("role","agent") == "developer"

from backend.storage.ai_knowledge_documents import KnowledgeDocuments

def _ai_knowledge_documents():
    return KnowledgeDocuments(DATA_DIR, AI_KNOWLEDGE_FILE, knowledge_index, logger, knowledge_write_lock)

def _read_ai_knowledge():
    return _ai_knowledge_documents().read()

def _edit_ai_knowledge():
    return _ai_knowledge_documents().edit()


def _ai_knowledge_matches(query,limit=12):
    items=_read_ai_knowledge()
    try:
        return knowledge_index.search(query,items,limit)
    except Exception as exc:
        logger.warning("Knowledge index unavailable: %s",exc)
        wanted=tokens(query)
        ranked=[(len(wanted & tokens(str(x.get("title",""))+" "+str(x.get("content","")))),x) for x in items]
        return [x for score,x in sorted(ranked,key=lambda pair:pair[0],reverse=True) if score][:limit]

from api.routes.ai_knowledge import register as _register_ai_knowledge
from backend.storage.knowledge_files import KnowledgeFiles
(api_ai_knowledge_analytics, api_ai_knowledge_reindex, api_ai_knowledge, api_ai_knowledge_upload, api_ai_knowledge_delete, api_ai_knowledge_attach, api_ai_knowledge_file, api_ai_knowledge_tags) = _register_ai_knowledge(app, logger, knowledge_index, lambda: _ai_is_trainer(), lambda: _read_ai_knowledge(), lambda: _edit_ai_knowledge(), lambda: load_cases(), lambda case: is_testing(case), lambda: _now_iso(), lambda: _ai_user_key(), lambda *args, **kwargs: _cf_ai(*args, **kwargs), files=KnowledgeFiles(lambda: DATA_DIR / "ai_knowledge_files"))


from backend.ai.chat_media import extract_chat_file

def _extract_ai_chat_file(f):
    return extract_chat_file(f, chat_store, process_video, transcribe_audio_with_metadata, MAX_VIDEO_BYTES)


AI_CHAT_FILE = DATA_DIR / "ai_chats.json"

def _ai_user_key():
    user=session.get("user") or {}
    if isinstance(user,dict):
        return str(user.get("id") or user.get("username") or user.get("email") or user.get("first_name") or "user")
    return str(user or "user")

def _user_chats():
    key = _ai_user_key()
    chats, revision = chat_store.read_versioned(key)
    g.ai_chat_revision = (key, revision)
    return chats

def _save_user_chats(chats):
    key = _ai_user_key()
    snapshot = getattr(g, 'ai_chat_revision', None)
    if not snapshot or snapshot[0] != key:
        raise ChatConflict('Reload chat before saving.')
    g.ai_chat_revision = (key, chat_store.save(key, chats, expected_revision=snapshot[1]))

@app.errorhandler(ChatConflict)
def _chat_conflict(exc):
    return jsonify(error=str(exc)),409

from backend.core.chat_presentation import chat_title as _chat_title, strip_live_board_context as _strip_live_board_context

def _now_iso():
    return chicago_now().isoformat(timespec="seconds")

from api.routes.ai_chats import register as _register_ai_chats
(api_ai_chats, api_ai_chat_item, api_ai_knowledge_options, api_ai_chat_file, api_ai_chat_file_delete, api_ai_chat_context, api_ai_status, api_video_transcript) = _register_ai_chats(app, logger, ai_serialized, lambda: _user_chats(), lambda chats: _save_user_chats(chats), lambda text: _chat_title(text), lambda: _now_iso(), lambda value: _strip_live_board_context(value), lambda: _read_ai_knowledge(), lambda file: _extract_ai_chat_file(file), lambda: chat_store, lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN), lambda: KURTEX_AI_MODEL, lambda: _ai_is_trainer(), lambda raw: transcribe_audio_with_metadata(raw), own_attachments=lambda messages: _ai_own_attachments(messages))


def _ai_settings_store():
    return DocumentState(DATA_DIR,"ai-settings",DATA_DIR/"ai_settings.json",dict)

def _ai_settings():
    try:return ai_settings.load(_ai_settings_store().read())
    except Exception:
        logger.exception("AI settings unreadable; using the defaults")
        return ai_settings.load({})

from api.routes.ai_settings import register as _register_ai_settings
api_ai_settings = _register_ai_settings(app, lambda: _ai_is_trainer(), lambda: _feedback_csrf_error(), lambda: _ai_settings_store())

def _ai_web_search(query, limit=5):
    return search_research(query,limit)

from api.routes.ai_chat import register as _register_ai_chat
from backend.ai.chat_text import _ai_own_attachments, _format_ai_context_block
_ai_chat = _register_ai_chat(
    app, logger, cf_ai=lambda *args, **kwargs: _cf_ai(*args, **kwargs), cf_ai_stream=lambda *args, **kwargs: _cf_ai_stream(*args, **kwargs),
    model=lambda: KURTEX_AI_MODEL, connection=lambda: {"account_id_set": bool(CLOUDFLARE_ACCOUNT_ID), "token_set": bool(CLOUDFLARE_API_TOKEN)},
    load_cases=lambda: load_cases(), agent_person=lambda case: agent_person(case), resolve_category=lambda case: _resolve_case_category(case),
    serialize_case=lambda case: serialize_case(case), user_key=lambda: _ai_user_key(), trainer=lambda: _ai_is_trainer(),
    user_chats=lambda: _user_chats(), save_user_chats=lambda chats: _save_user_chats(chats), user_lock=lambda: _ai_user_lock(),
    chat_store=lambda: chat_store, learning_store=lambda: learning_store, fleet_store=lambda: fleet_knowledge_store,
    read_knowledge=lambda: _read_ai_knowledge(), knowledge_matches=lambda query, limit: _ai_knowledge_matches(query, limit),
    read_notes=lambda: _read_knowledge(), parts_reference=lambda: _read_ai_parts_manual(), current_settings=lambda: _ai_settings(),
    web_search=lambda query, limit: _ai_web_search(query, limit), notify=lambda *args: _notify_user(*args))
_ai_answering, _ai_context, api_ai_chat = _ai_chat._ai_answering, _ai_chat._ai_context, _ai_chat.api_ai_chat
_try_fast_board_summary_answer, _try_fast_case_query_answer, _ai_expense_action = _ai_chat._try_fast_board_summary_answer, _ai_chat._try_fast_case_query_answer, _ai_chat._ai_expense_action


# в”Ђв”Ђ Auth в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ

def _remembered_web_accounts():
    signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-account-picker-v1")
    try:
        ids = signer.loads(request.cookies.get("kurtex_accounts", ""), max_age=2592000)
        return [int(uid) for uid in ids[:5]] if isinstance(ids, list) else []
    except (BadSignature, ValueError, TypeError):
        return []


def _web_remember_grants():
    signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-web-remember-v1")
    try:
        values = signer.loads(request.cookies.get("kurtex_remember", ""), max_age=2592000)
        if not isinstance(values, dict):
            return {}
        return {key: value for key, value in list(values.items())[:5]
                if isinstance(key, str) and key.isdecimal() and len(key) <= 20
                and isinstance(value, str) and len(value) == 43}
    except (BadSignature, ValueError, TypeError):
        return {}


def _write_web_remember_grants(response, values):
    if values:
        signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-web-remember-v1")
        response.set_cookie("kurtex_remember", signer.dumps(values), max_age=2592000,
                            secure=True, httponly=True, samesite="Lax", path="/")
    else:
        response.delete_cookie("kurtex_remember", path="/", secure=True, httponly=True, samesite="Lax")


def _update_web_remember_grants(response, ids, current_uid=None, remember=False):
    from backend import web_remember_grants
    values = _web_remember_grants()
    allowed = {str(uid) for uid in ids}
    current = str(current_uid) if current_uid is not None else None
    for key in list(values):
        if key not in allowed or key == current:
            web_remember_grants.revoke(DATA_DIR, int(key), values.pop(key))
    if remember and current in allowed:
        values[current] = web_remember_grants.issue(DATA_DIR, current_uid)
    _write_web_remember_grants(response, values)


def _finish_web_login(user_id, stored, data, remember):
    # Preserve only an in-progress PKCE bridge; regenerate identity and CSRF.
    pending = session.get("web_sso_pending")
    previous = session.get("web_previous_browser_session")
    current = session.get("user") or {}
    if current.get("id") and session.get("web_session_id"):
        previous = {"uid": current["id"], "token": session["web_session_id"]}
    # Only a completed, authenticated sign-in retires this browser's former
    # central session. Linked desktop/board tokens then fail validation.
    if previous and previous.get("uid") and previous.get("token"):
        web_security.revoke(DATA_DIR, previous["uid"], web_security.digest(previous["token"]))
    session.clear()
    if pending:
        session["web_sso_pending"] = pending
    session.permanent = remember
    session["user"] = {
        "id": user_id, "first_name": data.get("first_name") or stored.get("name") or "",
        "username": data.get("username") or stored.get("username") or "",
        "photo_url": data.get("photo_url", ""), "role": stored.get("role", "agent"),
    }
    session["workspace_csrf"] = secrets.token_urlsafe(32)
    session["web_session_id"] = web_security.issue(DATA_DIR,user_id,"backend")
    response = web_login_complete(user_id)
    if response is None:
        response = redirect("/")
    previous_ids = _remembered_web_accounts()
    ids = [uid for uid in previous_ids if uid != user_id]
    if remember:
        ids.insert(0, user_id)
    ids = ids[:5]
    if remember or ids != previous_ids:
        _write_remembered_web_accounts(response, ids)
    _update_web_remember_grants(response, ids, user_id, remember)
    # AJAX sign-in must not follow the cross-origin SSO redirect in fetch.
    # Keep cookies on the same response, then let the browser navigate once.
    if request.method == "POST" and request.headers.get("X-Kurtex-Login") == "partial":
        destination = response.headers.get("Location")
        if destination:
            response.set_data(json.dumps({"next_url": destination}))
            response.status_code = 200
            response.mimetype = "application/json"
            response.headers.pop("Location", None)
    return response

def _write_remembered_web_accounts(response, ids):
    if ids:
        signer = URLSafeTimedSerializer(app.secret_key, salt="kurtex-account-picker-v1")
        response.set_cookie("kurtex_accounts", signer.dumps(ids[:5]), max_age=2592000,
                            secure=True, httponly=True, samesite="Lax", path="/")
    else:
        response.delete_cookie("kurtex_accounts", path="/", secure=True, httponly=True, samesite="Lax")


def _web_login_csrf_valid():
    token = session.get("web_login_csrf")
    return bool(token and secrets.compare_digest(token, request.form.get("csrf", "")))


from api.routes.auth import register as _register_auth
telegram_auth, account_code_login, remembered_account_login, forget_accounts, forget_account, logout = _register_auth(app, DATA_DIR, logger, verify_telegram_login, _web_login_csrf_valid, _finish_web_login, _remembered_web_accounts, _web_remember_grants, _write_remembered_web_accounts, _update_web_remember_grants)

from api.routes.preferences import register as _register_preferences
api_overview_preferences, api_interface_preferences, api_home_grid_preferences, api_home_notes = _register_preferences(app)

from backend.core.role_policy import ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES

def _load_role_permissions():
    data = {k: list(v) for k, v in ROLE_PERMISSION_DEFAULTS.items()}
    try:
        with kurtex_db.read_conn(DATA_DIR) as conn:
            rows = conn.execute("SELECT role, pages_json FROM role_permissions").fetchall()
            seeded = conn.execute("SELECT value FROM meta WHERE key='shifts_perm_seeded'").fetchone()
            fb_seeded = conn.execute("SELECT value FROM meta WHERE key='bot_issues_perm_seeded'").fetchone()
            users_seeded = conn.execute("SELECT value FROM meta WHERE key='users_perm_seeded'").fetchone()
            for r in rows:
                role = r["role"]
                if role in ("agent", "super_admin"):
                    vals = json.loads(r["pages_json"])
                    if isinstance(vals, list):
                        data[role] = [x for x in vals if x in ROLE_PERMISSION_PAGES or x == "my_profile"]
            if rows and not seeded and "shifts" not in data["super_admin"]:
                data["super_admin"].append("shifts")
            if rows and not fb_seeded and "bot_issues" not in data["super_admin"]:
                data["super_admin"].append("bot_issues")
            if rows and not users_seeded and "users" not in data["super_admin"]:
                data["super_admin"].append("users")
        if rows and (not seeded or not fb_seeded or not users_seeded):
            with kurtex_db.write_tx(DATA_DIR) as wconn:
                wconn.execute(
                    "INSERT INTO role_permissions(role, pages_json) VALUES('super_admin', ?) "
                    "ON CONFLICT(role) DO UPDATE SET pages_json=excluded.pages_json",
                    (json.dumps(data["super_admin"]),),
                )
                for mkey in ("shifts_perm_seeded", "bot_issues_perm_seeded", "users_perm_seeded"):
                    wconn.execute(
                        "INSERT INTO meta(key, value) VALUES(?, '1') "
                        "ON CONFLICT(key) DO UPDATE SET value='1'",
                        (mkey,),
                    )
    except Exception as e:
        logger.warning("Role permissions read failed: %s", e)
    data["developer"] = list(ROLE_PERMISSION_DEFAULTS["developer"])
    for role in data:
        if "overview" not in data[role]: data[role].insert(0, "overview")
        if "my_profile" not in data[role]: data[role].append("my_profile")
        if "report_issue" not in data[role]: data[role].append("report_issue")
    return data

def _save_role_permissions(data, *, editable_roles=("agent", "super_admin")):
    existing = _load_role_permissions()
    clean = {}
    with kurtex_db.write_tx(DATA_DIR) as conn:
        for role in ("agent", "super_admin"):
            vals = data.get(role, existing[role]) if role in editable_roles else existing[role]
            clean[role] = [x for x in ROLE_PERMISSION_PAGES if x in vals]
            if "overview" not in clean[role]: clean[role].insert(0, "overview")
            conn.execute(
                "INSERT INTO role_permissions(role, pages_json) VALUES(?, ?) "
                "ON CONFLICT(role) DO UPDATE SET pages_json=excluded.pages_json",
                (role, json.dumps(clean[role])),
            )
        for mkey in ("shifts_perm_seeded", "bot_issues_perm_seeded", "users_perm_seeded"):
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, '1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'",
                (mkey,),
            )
    return clean

def _website_role(role):
    return "super_admin" if role in ("manager","admin","super_admin") else ("developer" if role=="developer" else "agent")

def _current_allowed_pages():
    user=session.get("user") or {}; return _load_role_permissions().get(_current_viewer_role(user), ROLE_PERMISSION_DEFAULTS["agent"])

def _users_manager_only():
    if _developer_only():
        return True
    user = session.get("user") or {}
    eff_role = _current_viewer_role(user)
    raw_role = str(user.get("role") or "agent").lower()
    return eff_role == "super_admin" or raw_role in ("manager", "admin", "super_admin")

@app.route("/api/developer/permissions", methods=["GET","PUT"])
def api_developer_permissions():
    if not session.get("user"): return jsonify({"error":"unauthorized"}),401
    if not _users_manager_only(): return jsonify({"error":"forbidden"}),403
    is_dev = _developer_only()
    if request.method=="GET": return jsonify({"permissions":_load_role_permissions(),"pages":ROLE_PERMISSION_PAGES,"can_edit_manager":is_dev})
    payload=request.get_json(silent=True) or {}; incoming=payload.get("permissions") or {}
    if not isinstance(incoming,dict): return jsonify({"error":"Invalid permissions."}),400
    editable = ("agent", "super_admin") if is_dev else ("agent",)
    saved=_save_role_permissions(incoming, editable_roles=editable)
    return jsonify({"ok":True,"permissions":_load_role_permissions(),"can_edit_manager":is_dev})

# в”Ђв”Ђ Developer workspace в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ
def _developer_only():
    user = session.get("user") or {}
    if not user.get("id"):
        return False
    with kurtex_db.read_conn(DATA_DIR) as conn:
        row = conn.execute("SELECT role FROM users WHERE id=?", (user["id"],)).fetchone()
    return bool(row and row["role"] == "developer")


from api.routes.developer_operations import register as _register_developer_operations
_register_developer_operations(app, DATA_DIR, logger, lambda: _feedback_csrf_error())

_DEV_SERVER_STARTED_AT = time.time()


@app.route("/api/developer/status")
def api_developer_status():
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    if not _developer_only(): return jsonify({"error":"forbidden"}), 403
    import platform, shutil, sys as _sys
    t0 = time.perf_counter()
    from backend.storage.user_store import get_all_users
    from backend.core.app_time import chicago_date_str, today_str
    data_dir = Path(os.getenv("DATA_DIR", "/app/data"))
    try:
        data_writable = data_dir.exists() and os.access(str(data_dir), os.W_OK)
    except Exception:
        data_writable = False
    try:
        cases = load_cases()
    except Exception:
        cases = []
    today = today_str()
    received_today = sum(1 for c in cases if chicago_date_str(c.get("opened_at")) == today)
    resolved_today = sum(1 for c in cases if c.get("status") == "done" and chicago_date_str(c.get("closed_at")) == today)
    assigned_now = sum(1 for c in cases if c.get("status") == "assigned")
    reported_now = sum(1 for c in cases if c.get("status") == "reported")
    done_total = sum(1 for c in cases if str(c.get("status") or "").lower() in ("done", "resolved", "closed"))
    missed_total = sum(1 for c in cases if str(c.get("status") or "").lower() == "missed")
    open_total = max(0, len(cases) - done_total)

    heartbeat = {}
    heartbeat_path = data_dir / "bot_runtime.json"
    try:
        heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8")) if heartbeat_path.exists() else {}
    except Exception:
        heartbeat = {}
    heartbeat_age = None
    bot_alive = False
    try:
        hb = datetime.fromisoformat(str(heartbeat.get("heartbeat_at") or "").replace("Z", "+00:00"))
        if hb.tzinfo is None: hb = hb.replace(tzinfo=timezone.utc)
        heartbeat_age = max(0, int((datetime.now(timezone.utc) - hb).total_seconds()))
        bot_alive = heartbeat_age <= 75 and bool(heartbeat.get("polling_running"))
    except Exception:
        pass
    uptime_seconds = None
    try:
        started = datetime.fromisoformat(str(heartbeat.get("started_at") or "").replace("Z", "+00:00"))
        if started.tzinfo is None: started = started.replace(tzinfo=timezone.utc)
        uptime_seconds = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
    except Exception:
        pass

    # System & resource telemetry
    memory_rss_mb = None
    try:
        import resource as _res
        rss = _res.getrusage(_res.RUSAGE_SELF).ru_maxrss
        memory_rss_mb = round(rss / (1024 * 1024), 1) if _sys.platform == "darwin" else round(rss / 1024.0, 1)
    except Exception:
        pass
    disk_info = {"total_gb": None, "used_gb": None, "free_gb": None, "used_pct": None}
    try:
        du = shutil.disk_usage(str(data_dir if data_dir.exists() else Path(".")))
        disk_info = {
            "total_gb": round(du.total / (1024 ** 3), 2),
            "used_gb": round(du.used / (1024 ** 3), 2),
            "free_gb": round(du.free / (1024 ** 3), 2),
            "used_pct": round((du.used / du.total) * 100, 1) if du.total else 0,
        }
    except Exception:
        pass

    # Storage file breakdown inside DATA_DIR
    storage_files = []
    storage_total_bytes = 0
    try:
        if data_dir.exists():
            for entry in data_dir.iterdir():
                if entry.is_file():
                    st = entry.stat()
                    storage_total_bytes += st.st_size
                    storage_files.append({
                        "name": entry.name,
                        "size_kb": round(st.st_size / 1024.0, 1),
                        "updated_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    })
            storage_files.sort(key=lambda x: x["size_kb"], reverse=True)
    except Exception:
        pass

    # AI & DB counters
    kb_count = 0
    try:
        kb_count = len(_read_ai_knowledge())
    except Exception:
        pass
    ai_chats_count = 0
    try:
        ai_chats_count = len(kurtex_db.list_ai_chats(DATA_DIR)) if hasattr(kurtex_db, "list_ai_chats") else 0
    except Exception:
        pass
    cases_version = None
    try:
        cases_version = kurtex_db.get_version("cases_version", DATA_DIR)
    except Exception:
        pass
    on_duty_count = 0
    active_shift_name = ""
    try:
        from backend.storage import shift_store
        snap = shift_store.get_on_duty_snapshot() if hasattr(shift_store, "get_on_duty_snapshot") else {}
        on_duty_count = len(snap.get("on_duty_users") or [])
        active_shift_name = str(snap.get("current_shift_name") or "")
    except Exception:
        pass

    all_users = get_all_users()
    ai_ok = bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN)
    tg_ok = bool(os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN"))
    env_name = "Railway" if os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID") else "Local"
    git_sha = (os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT") or "")[:8]
    git_branch = os.getenv("RAILWAY_GIT_BRANCH") or ""
    response_ms = round((time.perf_counter() - t0) * 1000, 1)

    return jsonify({
        "telegram_configured": tg_ok,
        "ai_configured": ai_ok,
        "data_writable": data_writable,
        "data_dir": str(data_dir),
        "case_count": len(cases),
        "user_count": len(all_users),
        "ai_model": KURTEX_AI_MODEL if ai_ok else "",
        "environment": env_name,
        "response_ms": response_ms,
        "system": {
            "python_version": platform.python_version(),
            "platform": platform.system(),
            "pid": os.getpid(),
            "api_uptime_seconds": max(0, int(time.time() - _DEV_SERVER_STARTED_AT)),
            "memory_rss_mb": memory_rss_mb,
            "disk": disk_info,
            "git_commit": git_sha,
            "git_branch": git_branch,
            "railway_service": os.getenv("RAILWAY_SERVICE_NAME") or heartbeat.get("railway_service", ""),
            "railway_environment": os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT") or heartbeat.get("railway_environment", ""),
            "railway_deployment_id": (os.getenv("RAILWAY_DEPLOYMENT_ID") or heartbeat.get("railway_deployment_id", ""))[:12],
            "server_time_chicago": chicago_now().strftime("%b %d, %I:%M %p %Z"),
            "server_time_utc": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        },
        "ai_stack": {
            "configured": ai_ok,
            "text_model": KURTEX_AI_FAST_TEXT_MODEL if ai_ok else "",
            "vision_model": KURTEX_AI_MODEL if ai_ok else "",
            "fast_case_engine": True,
            "knowledge_count": kb_count,
            "chats_count": ai_chats_count,
        },
        "storage": {
            "data_dir": str(data_dir),
            "writable": data_writable,
            "total_mb": round(storage_total_bytes / (1024 * 1024), 2),
            "file_count": len(storage_files),
            "files": storage_files[:8],
        },
        "queue_metrics": {
            "total_cases": len(cases),
            "open_cases": open_total,
            "assigned_now": assigned_now,
            "reported_now": reported_now,
            "missed_cases": missed_total,
            "done_cases": done_total,
            "cases_version": cases_version,
            "on_duty_count": on_duty_count,
            "active_shift_name": active_shift_name,
        },
        "env_checks": [
            {"key": "BOT_TOKEN", "ok": tg_ok, "detail": "Telegram bot credentials"},
            {"key": "CLOUDFLARE_AI", "ok": ai_ok, "detail": "Workers AI account + token"},
            {"key": "DATA_DIR", "ok": data_writable, "detail": str(data_dir)},
            {"key": "SESSION_SECRET", "ok": bool(os.getenv("SESSION_SECRET") or os.getenv("SECRET_KEY")), "detail": "Signed session cookie key"},
            {"key": "RAILWAY_RUNTIME", "ok": env_name == "Railway", "detail": env_name},
        ],
        "bot_runtime": {
            "alive": bot_alive,
            "heartbeat_age_seconds": heartbeat_age,
            "uptime_seconds": uptime_seconds,
            "started_at": heartbeat.get("started_at"),
            "last_update_at": heartbeat.get("last_update_at"),
            "updates_processed": heartbeat.get("updates_processed", 0),
            "callbacks_processed": heartbeat.get("callbacks_processed", 0),
            "polling_running": bool(heartbeat.get("polling_running")),
            "username": heartbeat.get("username", ""),
            "railway_service": heartbeat.get("railway_service", ""),
            "railway_environment": heartbeat.get("railway_environment", ""),
            "railway_deployment_id": heartbeat.get("railway_deployment_id", ""),
            "received_today": received_today,
            "resolved_today": resolved_today,
            "assigned_now": assigned_now,
            "reported_now": reported_now,
        },
    })

@app.route("/api/developer/test/telegram", methods=["POST"])
def api_developer_test_telegram():
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    if not _developer_only(): return jsonify({"error":"forbidden"}), 403
    token = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
    if not token: return jsonify({"ok":False,"error":"Telegram bot token is not configured"}), 503
    try:
        import urllib.request
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not payload.get("ok"): raise RuntimeError("Telegram API returned an unsuccessful response")
        result = payload.get("result") or {}
        return jsonify({"ok":True,"username":result.get("username",""),"id":result.get("id")})
    except Exception as e:
        logger.warning("Developer Telegram connection test failed: %s", e)
        return jsonify({"ok":False,"error":"Telegram connection failed. Check Railway logs."}), 503

@app.route("/api/developer/users", methods=["GET", "POST"])
def api_developer_users():
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    if not _users_manager_only(): return jsonify({"error":"forbidden"}), 403
    from backend.storage.user_store import get_all_user_dicts, add_user, VALID_ROLES
    is_dev = _developer_only()
    if request.method == "GET":
        from backend.storage.case_store import get_workspace_board_cases
        active_counts = {}
        try:
            for bc in get_workspace_board_cases("2026-10-12"):
                aid = str(bc.get("agent_id") or "").strip()
                if aid:
                    active_counts[aid] = active_counts.get(aid, 0) + 1
        except Exception:
            pass
        users = []
        for u in sorted(get_all_user_dicts(), key=lambda u: ((u.get("name") or "").lower(), str(u.get("id")))):
            users.append({**u, "active_cases": active_counts.get(str(u.get("id") or ""), 0)})
        return jsonify({"users": users, "can_manage_developers": is_dev, "can_edit_users": is_dev})
    payload = request.get_json(silent=True) or {}
    try: user_id = int(str(payload.get("id", "")).strip())
    except Exception: return jsonify({"error":"Enter a valid Telegram user ID."}), 400
    name = str(payload.get("name") or "").strip()
    username = str(payload.get("username") or "").strip().lstrip("@")
    role = str(payload.get("role") or "agent").strip()
    if not name: return jsonify({"error":"Name is required."}), 400
    if role not in VALID_ROLES: return jsonify({"error":"Invalid role."}), 400
    if role == "developer" and not is_dev:
        return jsonify({"error":"Only developers can create or assign developer access."}), 403
    if not add_user(user_id, name, username, role): return jsonify({"error":"Unable to save user."}), 400
    return jsonify({"ok":True})

@app.route("/api/developer/users/<int:user_id>", methods=["PATCH", "DELETE"])
def api_developer_user(user_id):
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    if not _users_manager_only(): return jsonify({"error":"forbidden"}), 403
    from backend.storage.user_store import get_user, edit_user, remove_user, VALID_ROLES
    from backend.storage.case_store import sync_user_display_on_cases
    is_dev = _developer_only()
    current_id = int(session["user"].get("id") or 0)
    target_user = get_user(user_id)
    if request.method == "DELETE":
        if target_user and target_user.get("role") == "developer" and not is_dev:
            return jsonify({"error":"Only developers can remove developer accounts."}), 403
        if user_id == current_id: return jsonify({"error":"You cannot remove your own access while signed in."}), 400
        if not remove_user(user_id): return jsonify({"error":"User not found."}), 404
        return jsonify({"ok":True})
    if not is_dev:
        return jsonify({"error":"Only developers can edit user accounts."}), 403
    payload = request.get_json(silent=True) or {}
    role = str(payload.get("role") or (target_user or {}).get("role") or "agent").strip()
    name = str(payload.get("name") or (target_user or {}).get("name") or "").strip()
    username = str(payload.get("username") if "username" in payload else (target_user or {}).get("username") or "").strip().lstrip("@")
    if role not in VALID_ROLES: return jsonify({"error":"Invalid role."}), 400
    if not name: return jsonify({"error":"Name is required."}), 400
    if user_id == current_id and _website_role(role) != _website_role(session["user"].get("role") or "agent"):
        return jsonify({"error":"You cannot change your own admin role while signed in."}), 400
    new_id = None
    if payload.get("new_id") not in (None, ""):
        try:
            new_id = int(str(payload.get("new_id")).strip())
        except Exception:
            return jsonify({"error":"Enter a valid Telegram user ID."}), 400
        if new_id != user_id and user_id == current_id:
            return jsonify({"error":"You cannot change your own active Telegram ID while signed in."}), 400
    extra = {k: payload[k] for k in ("title", "phone", "email", "notes") if k in payload} or None
    try:
        ok = edit_user(user_id, name, username, role, new_user_id=new_id, extra=extra)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not ok:
        return jsonify({"error":"User not found."}), 404
    effective_id = new_id if new_id is not None else user_id
    synced_cases = 0
    if payload.get("sync_case_names", True):
        synced_cases = sync_user_display_on_cases(effective_id, name, username)
    return jsonify({"ok":True, "id": effective_id, "synced_cases": synced_cases})


@app.route("/api/developer/users/<int:user_id>/cases", methods=["GET", "POST"])
def api_developer_user_cases(user_id):
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    if not _users_manager_only(): return jsonify({"error":"forbidden"}), 403
    from backend.storage.user_store import get_user, get_all_user_dicts
    from backend.storage.case_store import bulk_update_user_cases, is_maintenance_report
    is_dev = _developer_only()
    target_user = get_user(user_id)
    if request.method == "GET":
        all_cases = load_cases()
        active_cases = []
        done_cases = []
        for c in all_cases:
            if not is_maintenance_report(c) or c.get("board_hidden"):
                continue
            if str(c.get("agent_id") or "") != str(user_id):
                continue
            if not is_dev and is_testing(c):
                continue
            row = serialize_case(c)
            if c.get("status") == "reported" and not c.get("closed_at") and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12":
                active_cases.append(row)
            elif c.get("status") == "done" and any(isinstance(h, dict) and h.get("action") == "close" for h in (c.get("workspace_history") or [])):
                done_cases.append(row)
        active_cases.sort(key=lambda r: r.get("reported_at") or r.get("opened_raw") or "", reverse=True)
        done_cases.sort(key=lambda r: r.get("closed") or "", reverse=True)
        roster = sorted(get_all_user_dicts(), key=lambda u: ((u.get("name") or "").lower(), str(u.get("id"))))
        return jsonify({
            "ok": True,
            "user": ({**target_user, "id": user_id} if target_user else {"id": user_id, "name": f"Agent {user_id}"}),
            "active_cases": active_cases,
            "done_cases": done_cases[:40],
            "roster": roster,
        })
    payload = request.get_json(silent=True) or {}
    actor = {**session["user"], "role": _current_viewer_role(session["user"])}
    try:
        res = bulk_update_user_cases(actor, user_id, payload)
        return jsonify({"ok": True, **res})
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

# в”Ђв”Ђ API в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ


from api.routes.parts_search import register as _register_parts_search
(_part_tokens, _serper_part_images, api_part_search, api_part_image) = _register_parts_search(app, logger)

from api.routes.parts_catalog import register as _register_parts_catalog
from api.routes.parts_intelligence import register as _register_parts_intelligence
(_is_parts_manager, _parts_manual_ai_call, api_parts_visual_asset, api_parts_manual_photo_bytes, api_parts_manual_photos, api_parts_manual, api_parts_manual_ai_enrich, api_parts_manual_item, api_parts_manual_refresh_ai, api_parts_manual_maintenance, api_parts_manual_maintenance_refresh) = _register_parts_catalog(app, logger, lambda user: _current_viewer_role(user), lambda *args, **kwargs: _cf_ai(*args, **kwargs), lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN))
_register_parts_intelligence(app, logger, lambda user: _current_viewer_role(user), lambda user: _is_parts_manager(user))

from api.routes.parts_import import register as _register_parts_import
(_extract_import_part_codes, _discover_part_import_sources, _import_busy_response, api_parts_manual_import_job, api_parts_manual_import_status, api_parts_manual_import_lock, api_parts_manual_import_unlock, api_parts_manual_import_sources, api_parts_manual_import_item) = _register_parts_import(app, logger, lambda user: _current_viewer_role(user), lambda *args, **kwargs: _parts_manual_ai_call(*args, **kwargs), lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN), lambda: load_cases(), lambda case: is_history_test_case(case), lambda name: is_test_group_name(name))

from api.routes.parts_related import register as _register_parts_related
(_find_cases_by_part_numbers, api_parts_manual_similar_cases_query, api_parts_manual_similar_cases) = _register_parts_related(app, lambda: load_cases(), lambda case: is_history_test_case(case), lambda name: is_test_group_name(name), lambda case: serialize_case(case))

_stats_cache_lock = Lock()
_stats_cache = {"entry": None}


@app.route("/api/stats")
def api_stats():
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    try:
        cache_key = None
        if load_cases is _DEFAULT_LOAD_CASES and (DATA_DIR / "kurtex.sqlite3").exists():
            try:
                ver = (kurtex_db.get_version("cases_version", DATA_DIR), kurtex_db.get_version("users_version", DATA_DIR))
                cache_key = (str(DATA_DIR.resolve()), ver, today_str())
                with _stats_cache_lock:
                    cached = _stats_cache.get("entry")
                    if cached and cached[0] == cache_key:
                        g.case_data_stale = cached[1]
                        return jsonify(cached[2])
            except Exception:
                cache_key = None

        cases = load_cases()
        from backend.core.operational_analytics import compute_stats
        from backend.storage.user_store import get_all_user_dicts
        try: users=get_all_user_dicts()
        except Exception: users=[]
        payload=compute_stats(cases,users,is_testing)
        today=today_str()
        if not getattr(g, "case_data_stale", False) and load_cases is _DEFAULT_LOAD_CASES and (DATA_DIR / "kurtex.sqlite3").exists():
            try:
                ver_after = (kurtex_db.get_version("cases_version", DATA_DIR), kurtex_db.get_version("users_version", DATA_DIR))
                with _stats_cache_lock:
                    _stats_cache["entry"] = ((str(DATA_DIR.resolve()), ver_after, today), False, payload)
            except Exception:
                pass
        return jsonify(payload)
    except DataUnavailable:
        raise
    except Exception as e:
        logger.error(f"api_stats error: {e}")
        return jsonify({"error": "Unable to load data. Please retry."}), 500


from backend.core.operational_analytics import build_kurtex_intelligence as _build_kurtex_intelligence, _ki_case_id

def build_kurtex_intelligence(cases):
    return _build_kurtex_intelligence(cases,is_testing)

KI_STATE_FILE=DATA_DIR/"kurtex_intelligence_state.json"
from backend.storage.document_state import DocumentState

def _ki_state_store():
    return DocumentState(DATA_DIR,"intelligence-state",KI_STATE_FILE,dict)

def _load_ki_state():
    return _ki_state_store().read()

@app.route("/api/kurtex_intelligence")
def api_kurtex_intelligence():
    if not session.get("user"): return jsonify({"error":"unauthorized"}),401
    try:
        findings,_=build_kurtex_intelligence(load_cases()); state=_load_ki_state()
        for f in findings: f["state"]=state.get(f["id"],{}).get("state","new")
        return jsonify({"findings":findings,"generated_at":chicago_now().isoformat(),"source":"live case history"})
    except Exception:
        logger.exception("Kurtex Intelligence failed");return jsonify({"error":"Unable to build intelligence."}),500


from api.routes.fleet_queries import register as _register_fleet_queries
api_fleet_expenses, api_unit, api_issue_search, api_fleet = _register_fleet_queries(app, logger, DataUnavailable, DATA_DIR, lambda *args, **kwargs: _current_allowed_pages(*args, **kwargs), lambda *args, **kwargs: chicago_now(*args, **kwargs), lambda *args, **kwargs: load_cases(*args, **kwargs), lambda *args, **kwargs: case_local_date(*args, **kwargs), lambda *args, **kwargs: _resolve_case_category(*args, **kwargs), lambda *args, **kwargs: serialize_case(*args, **kwargs), lambda *args, **kwargs: fmt_dt(*args, **kwargs), lambda *args, **kwargs: _cf_ai(*args, **kwargs))

@app.route("/api/kurtex_intelligence/state",methods=["POST"])
def api_kurtex_intelligence_state():
    if not session.get("user"): return jsonify({"error":"unauthorized"}),401
    body=request.get_json(silent=True)
    if not isinstance(body,dict):return jsonify({"error":"Invalid intelligence state."}),400
    fid=str(body.get("id") or "").strip(); value=str(body.get("state") or "").strip().lower()
    if not fid or value not in {"new","watching","acknowledged","investigating","resolved","dismissed"}: return jsonify({"error":"Invalid intelligence state."}),400
    with _ki_state_store().edit() as state:
        state[fid]={"state":value,"updated_at":chicago_now().isoformat(),"updated_by":(session.get("user") or {}).get("first_name","")}
    return jsonify({"ok":True,"state":value})

from api.routes.home import register as _register_home
(_home_timestamp, _home_case_active, _home_case_attention, api_home_briefing, _cached_home_briefing, api_home_agent_dashboard, api_home_ai_summary) = _register_home(app, logger, lambda: load_cases(), lambda c: case_local_date(c), lambda c: is_testing(c), lambda c: serialize_case(c), lambda *args, **kwargs: _cf_ai(*args, **kwargs), lambda: _current_allowed_pages(), lambda v: chicago_timestamp(v), lambda: chicago_now())


import sys as _sys
from api.routes.workspace_board import register_workspace_routes as _register_workspace_routes
_register_workspace_routes(_sys.modules[__name__])

_case_intelligence_cache = {"signature": None, "tags": {}}
_case_intelligence_lock = Lock()


def _cached_case_intelligence_tags():
    """Compute fleet intelligence once per case version, not per agent/case."""
    try:
        signature = (str(DATA_DIR), kurtex_db.get_version("cases_version", DATA_DIR))
    except Exception:
        signature = None
    with _case_intelligence_lock:
        if signature is not None and _case_intelligence_cache["signature"] == signature:
            return _case_intelligence_cache["tags"]
        _, tags = build_kurtex_intelligence([c for c in load_cases() if not is_testing(c)])
        if signature is not None and not getattr(g, "case_data_stale", False):
            _case_intelligence_cache.update(signature=signature, tags=tags)
        return tags


from api.routes.case_queries import register as _register_case_queries
api_cases = _register_case_queries(app, logger, DataUnavailable, lambda *args, **kwargs: _current_allowed_pages(*args, **kwargs), lambda *args, **kwargs: valid_date(*args, **kwargs), lambda *args, **kwargs: load_cases(*args, **kwargs), lambda *args, **kwargs: chicago_date_str(*args, **kwargs), lambda *args, **kwargs: is_testing(*args, **kwargs), lambda *args, **kwargs: chicago_now(*args, **kwargs), lambda *args, **kwargs: _home_case_attention(*args, **kwargs), lambda *args, **kwargs: case_local_date(*args, **kwargs), lambda *args, **kwargs: today_str(*args, **kwargs), lambda *args, **kwargs: week_start_str(*args, **kwargs), lambda *args, **kwargs: is_history_test_case(*args, **kwargs), lambda *args, **kwargs: _cached_case_intelligence_tags(*args, **kwargs), lambda *args, **kwargs: serialize_case(*args, **kwargs), lambda *args, **kwargs: _ki_case_id(*args, **kwargs), lambda *args, **kwargs: agent_person(*args, **kwargs))

def _case_telegram_media(c):
    from backend.core.case_presentation import telegram_media_metadata

    return telegram_media_metadata(c, previewable=bool(BOT_TOKEN))


@app.route("/api/workspace/cases/<case_id>/telegram-media/<int:index>", methods=["DELETE"])
def api_workspace_telegram_media_delete(case_id, index):
    actor, error = _workspace_actor()
    if error:
        return error
    from backend.storage.case_store import workspace_telegram_media_remove
    try:
        removed = workspace_telegram_media_remove(actor, case_id, index)
        file_id = (str(removed[1]) if isinstance(removed, (tuple, list)) and len(removed) > 1
                   else str(removed.get("file_id") or removed.get("id") or "") if isinstance(removed, dict) else "")
        if file_id:
            cache_key = hashlib.sha256(file_id.encode()).hexdigest()
            cache_dir = DATA_DIR / "telegram_media_cache"
            (cache_dir / (cache_key + ".bin")).unlink(missing_ok=True)
            (cache_dir / (cache_key + ".json")).unlink(missing_ok=True)
        return jsonify({"ok": True, "message": "Telegram attachment removed from this case."})
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Unable to remove Telegram attachment reference")
        return jsonify({"error": "Could not remove the attachment. Try again."}), 503

@app.route("/api/cases/<case_id>/media/<int:index>")
def api_case_telegram_media(case_id, index):
    """Authenticated, bounded Telegram file proxy for report previews.

    Telegram file IDs and the bot token remain on the server. This is read-only.
    """
    actor, error = _workspace_actor_read()
    if error:
        return error
    if not BOT_TOKEN:
        return jsonify({"error": "Telegram media service is not configured."}), 503
    try:
        case = next((c for c in load_cases() if c.get("id") == case_id), None)
        if not case:
            return jsonify({"error": "Case not found."}), 404
        media = case.get("media") or []
        if index < 0 or index >= len(media):
            return jsonify({"error": "Attachment not found."}), 404
        entry = media[index]
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            kind, file_id = str(entry[0]), str(entry[1])
        elif isinstance(entry, dict):
            kind = str(entry.get("type") or entry.get("kind") or "")
            file_id = str(entry.get("file_id") or entry.get("id") or "")
        else:
            return jsonify({"error": "Attachment unavailable."}), 404
        if kind not in ("photo", "video", "document") or not file_id or len(file_id) > 512:
            return jsonify({"error": "Attachment unavailable."}), 404
        # Cache successful downloads on the existing persistent volume. This avoids
        # expired Telegram download URLs and repeated requests for the same file.
        cache_key = hashlib.sha256(file_id.encode()).hexdigest()
        cache_dir = DATA_DIR / "telegram_media_cache"
        cache_path = cache_dir / (cache_key + ".bin")
        meta_path = cache_dir / (cache_key + ".json")
        if cache_path.is_file() and meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if cache_path.stat().st_size <= 20 * 1024 * 1024:
                    return send_file(cache_path, mimetype=meta.get("mime", "application/octet-stream"),
                                     as_attachment=False, download_name=meta.get("filename", "attachment"),
                                     max_age=300)
            except (OSError, ValueError):
                logger.warning("Cached Telegram file is damaged; retrying upstream")
        import urllib.error
        from time import sleep
        info_url = "https://api.telegram.org/bot" + BOT_TOKEN + "/getFile?" + urllib.parse.urlencode({"file_id": file_id})
        info = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(info_url, timeout=15) as resp:
                    info = json.loads(resp.read(32768))
                break
            except urllib.error.HTTPError as exc:
                # Telegram responds HTTP 400 for videos above the public Bot API
                # download limit, before returning file_size / file_path.
                message = ""
                try:
                    detail = json.loads(exc.read(8192))
                    message = str(detail.get("description", "")).lower()
                except (ValueError, OSError):
                    pass
                if "too big" in message or "too large" in message or "file is too" in message:
                    return jsonify({"error": "This Telegram video exceeds the 20 MB Bot API download limit. Re-upload the original video directly to this case (up to 50 MB for videos), or compress it first.", "code": "telegram_file_too_large"}), 413
                if exc.code in (429, 500, 502, 503, 504) and attempt == 0:
                    sleep(0.4)
                    continue
                if exc.code in (400, 404):
                    return jsonify({"error": "Telegram no longer provides this file to the bot. Ask the sender to re-upload the original to the case.", "code": "telegram_file_unavailable"}), 404
                logger.warning("Telegram getFile failed with HTTP %s", exc.code)
                return jsonify({"error": "Telegram is temporarily unable to provide this file. Retry shortly.", "code": "telegram_upstream"}), 502
            except (TimeoutError, urllib.error.URLError) as exc:
                if attempt == 0:
                    sleep(0.4)
                    continue
                logger.warning("Telegram getFile network failure: %s", type(exc).__name__)
                return jsonify({"error": "Telegram connection timed out. Please retry.", "code": "telegram_timeout"}), 504
        if not info or not info.get("ok") or not isinstance(info.get("result"), dict):
            return jsonify({"error": "Telegram file reference is unavailable. Ask the sender to re-upload the original.", "code": "telegram_file_unavailable"}), 404
        result = info["result"]
        if int(result.get("file_size") or 0) > 20 * 1024 * 1024:
            return jsonify({"error": "This Telegram video exceeds the 20 MB Bot API download limit. Re-upload the original directly to the case (up to 50 MB for videos), or compress it first.", "code": "telegram_file_too_large"}), 413
        file_path = str(result.get("file_path") or "")
        if not file_path or file_path.startswith("/") or ".." in file_path.split("/") or "://" in file_path:
            return jsonify({"error": "Telegram returned an invalid file path.", "code": "telegram_invalid_path"}), 502
        safe_path = "/".join(urllib.parse.quote(segment, safe="") for segment in file_path.split("/"))
        download_url = "https://api.telegram.org/file/bot" + BOT_TOKEN + "/" + safe_path
        content = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(download_url, timeout=40) as resp:
                    content = resp.read(20 * 1024 * 1024 + 1)
                break
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == 0:
                    sleep(0.4)
                    continue
                logger.warning("Telegram file download failed: %s", type(exc).__name__)
                return jsonify({"error": "Telegram video download timed out. Retry or upload the original to the case.", "code": "telegram_timeout"}), 504
        if content is None:
            return jsonify({"error": "Telegram video could not be downloaded. Please retry.", "code": "telegram_upstream"}), 502
        if len(content) > 20 * 1024 * 1024:
            return jsonify({"error": "This Telegram file exceeds the 20 MB Bot API download limit. Re-upload the original directly to the case.", "code": "telegram_file_too_large"}), 413
        extension = Path(file_path).suffix.lower()
        mime = {".jpg":"image/jpeg", ".jpeg":"image/jpeg", ".png":"image/png",
                ".webp":"image/webp", ".gif":"image/gif", ".pdf":"application/pdf",
                ".mp4":"video/mp4", ".mov":"video/quicktime", ".webm":"video/webm", ".txt":"text/plain"}.get(extension)
        if not mime:
            mime = {"photo":"image/jpeg", "video":"video/mp4"}.get(kind, "application/octet-stream")
        filename = Path(file_path).name.replace('"', '')[:160] or (kind + extension)
        # Cache best-effort. A missing or read-only volume must not break previews.
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            temp_path = cache_dir / (cache_key + ".tmp")
            temp_path.write_bytes(content)
            os.replace(temp_path, cache_path)
            meta_path.write_text(json.dumps({"mime": mime, "filename": filename}), encoding="utf-8")
        except OSError:
            logger.warning("Unable to cache Telegram attachment on persistent volume")
        disposition = "inline" if mime.startswith(("image/", "video/")) or mime == "application/pdf" else "attachment"
        return Response(content, mimetype=mime, headers={
            "Content-Disposition": disposition + '; filename="' + filename + '"',
            "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})
    except Exception:
        logger.exception("Telegram report media preview failed")
        return jsonify({"error": "Unable to retrieve this Telegram attachment. Retry or re-upload the original to the case.", "code": "telegram_upstream"}), 502

from backend.ai.issue_summaries import summarize as _summarize_issue
_ISSUE_SUMMARY_FILE = DATA_DIR / "issue_summaries.json"


def _issue_summary_for(text):
    from backend.storage.document_state import DocumentState
    state = DocumentState(DATA_DIR, "issue-summaries", _ISSUE_SUMMARY_FILE, dict)
    return _summarize_issue(text, state=state, ai_call=_cf_ai, logger=logger)


@app.route("/api/case-summary")
def api_case_summary():
    if not session.get("user"): return jsonify({"error": "unauthorized"}), 401
    case_id = request.args.get("id", "").strip()
    if not case_id: return jsonify({"error": "no id"}), 400
    try:
        if load_cases is _DEFAULT_LOAD_CASES and case_store._storage_dir().resolve() == DATA_DIR.resolve():
            raw_case, ambiguous = case_store.get_case_or_prefix(case_id)
            if ambiguous: return jsonify({"error": "Ambiguous case ID. Use the full ID."}), 409
            case = normalize_case(raw_case) if raw_case else None
        else:
            cases = load_cases()
            found = [c for c in cases if c["id"] == case_id] or [c for c in cases if c["id"].startswith(case_id)]
            if len(found) > 1: return jsonify({"error": "Ambiguous case ID. Use the full ID."}), 409
            case = found[0] if found else None
        if not case: return jsonify({"error": "not found"}), 404
        text = case.get("issue_text") or case.get("description") or ""
        summary, ai = _issue_summary_for(text)
        return jsonify({"summary": summary, "ai": ai})
    except Exception as exc:
        logger.warning("api_case_summary error: %s", exc)
        return jsonify({"error": "summary unavailable"}), 500


def _current_viewer_role(session_user):
    from backend.storage.user_store import get_user
    uid = (session_user or {}).get("id")
    stored = get_user(uid) if uid is not None else None
    return _website_role((stored or session_user or {}).get("role"))


def _normalize_case_notes(notes):
    from backend.storage.user_store import get_all_user_dicts
    from backend.core.note_presentation import normalize_case_notes
    return normalize_case_notes(notes,get_all_user_dicts(),_website_role)


from api.routes.case_detail import register as _register_case_detail
api_case_detail = _register_case_detail(app, logger, DataUnavailable, DATA_DIR, lambda: load_cases is _DEFAULT_LOAD_CASES, lambda *args, **kwargs: load_cases(*args, **kwargs), lambda *args, **kwargs: normalize_case(*args, **kwargs), lambda *args, **kwargs: serialize_case(*args, **kwargs), lambda *args, **kwargs: _cached_case_intelligence_tags(*args, **kwargs), lambda *args, **kwargs: _ki_case_id(*args, **kwargs), lambda *args, **kwargs: fmt_dt(*args, **kwargs), lambda *args, **kwargs: fmt_secs(*args, **kwargs), lambda *args, **kwargs: _request_issue_categories(*args, **kwargs), lambda *args, **kwargs: _workspace_can_move(*args, **kwargs), lambda *args, **kwargs: _case_telegram_media(*args, **kwargs), lambda *args, **kwargs: _normalize_case_notes(*args, **kwargs), lambda *args, **kwargs: _current_viewer_role(*args, **kwargs), lambda *args, **kwargs: _workspace_can_manage(*args, **kwargs), lambda *args, **kwargs: _load_role_permissions(*args, **kwargs), lambda *args, **kwargs: _workspace_actor_read(*args, **kwargs), lambda *args, **kwargs: _request_expense_types(*args, **kwargs))

@app.route("/api/agent")
def api_agent():
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    agent_name = request.args.get("name","").strip()
    agent_uname = norm_uname(request.args.get("username",""))
    if not agent_name: return jsonify({"error":"no name"}), 400
    period = request.args.get("period","all").strip().lower()
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, min(int(request.args.get("limit", 15)), 100))
    except (TypeError, ValueError):
        limit = 15
    try:
        dup_names = _duplicate_user_names()
        cases = [c for c in load_cases() if matches_agent(c, {"id":request.args.get("id"), "name":agent_name, "username":agent_uname}, duplicate_names=dup_names)]
        total  = len(cases)
        done   = sum(1 for c in cases if c.get("status") == "done")
        missed = sum(1 for c in cases if c.get("status") == "missed")
        rt     = [c["response_secs"] for c in cases if c.get("response_secs") is not None]
        avg    = int(sum(rt)/len(rt)) if rt else 0

        if period == "today":
            bound = today_str()
            period_cases = [c for c in cases if case_local_date(c) == bound]
        elif period == "week":
            bound = week_start_str()
            period_cases = [c for c in cases if case_local_date(c) >= bound]
        elif period == "month":
            bound = month_start_str()
            period_cases = [c for c in cases if case_local_date(c) >= bound]
        else:
            period = "all"
            period_cases = cases

        period_total  = len(period_cases)
        period_done   = sum(1 for c in period_cases if c.get("status") == "done")
        period_missed = sum(1 for c in period_cases if c.get("status") == "missed")
        status_filter = request.args.get("status", "").strip().lower()
        query = request.args.get("search", "").strip().lower()
        if status_filter == "active":
            period_cases = [c for c in period_cases if c.get("status") in ("open", "assigned", "reported")]
        elif status_filter:
            period_cases = [c for c in period_cases if c.get("status") == status_filter]
        if query:
            period_cases = [c for c in period_cases if query in " ".join(str(c.get(k) or "") for k in ("unit_number", "issue_text", "description", "report_driver", "driver_name", "location")).lower()]
        period_cases.sort(key=lambda c: c.get("opened_at", ""), reverse=request.args.get("sort") != "oldest")
        filtered_total = len(period_cases)
        page = period_cases[offset:offset+limit]

        return jsonify({
            "name": agent_name, "total": total, "done": done, "missed": missed,
            "avg_resp": fmt_secs(avg), "rate": round(done/total*100) if total else 0,
            "active": sum(1 for c in cases if c.get("status") in ("open", "assigned", "reported")),
            "filtered_total": filtered_total,
            "period": period,
            "period_stats": {
                "total": period_total, "done": period_done, "missed": period_missed,
                "rate": round(period_done/period_total*100) if period_total else 0,
            },
            "cases": [serialize_case(c) for c in page],
            "offset": offset, "limit": limit,
            "has_more": offset + limit < filtered_total,
        })
    except DataUnavailable:
        raise
    except Exception as e:
        logger.error(f"api_agent error: {e}")
        return jsonify({"error": "Unable to load data. Please retry."}), 500


@app.route("/api/agents")
def api_agents():
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    if "agents" not in _current_allowed_pages():
        return jsonify({"error":"forbidden"}), 403
    try:
        cases = load_cases()
        users = []
        all_users = []
        try:
            from backend.storage.user_store import get_all_user_dicts
            all_users = get_all_user_dicts()
            users = [u for u in all_users if (u.get("role") or "") in ("agent","super_admin","developer")]
        except Exception as e:
            logger.error(f"user_store error: {e}")
        dup_names = _duplicate_user_names(all_users)
        if not users:
            seen = {}
            for c in cases:
                name = (c.get("agent_name") or "").strip()
                if name and name not in seen:
                    seen[name] = {"name": name, "username": c.get("agent_username",""), "role": "agent"}
            users = list(seen.values())
        result = []
        for u in users:
            name = (u.get("name") or "").strip()
            if not name: continue
            uname = norm_uname(u.get("username"))
            agent_cases = [c for c in cases if matches_agent(c, u, duplicate_names=dup_names)]
            total  = len(agent_cases)
            done   = sum(1 for c in agent_cases if c.get("status") == "done")
            missed = sum(1 for c in agent_cases if c.get("status") == "missed")
            rt     = [c["response_secs"] for c in agent_cases if c.get("response_secs") is not None]
            avg    = int(sum(rt)/len(rt)) if rt else 0
            result.append({
                "id":       u.get("id", ""),
                "name":     name,
                "username": u.get("username",""),
                "role": u.get("role") or "agent",
                "total":    total, "done": done, "missed": missed,
                "avg_resp": fmt_secs(avg),
                "rate":     round(done/total*100) if total else 0,
            })
        result.sort(key=lambda x: -x["total"])
        return jsonify(result)
    except DataUnavailable:
        raise
    except Exception as e:
        logger.error(f"api_agents error: {e}")
        return jsonify({"error": "Unable to load data. Please retry."}), 500


_AVATAR_CACHE = {}  # tg_user_id -> (expires_at, bytes_or_None, mime)
_AVATAR_TTL_OK = 6 * 3600
_AVATAR_TTL_MISS = 1800


@app.route("/api/avatar/<int:tg_user_id>")
def api_telegram_avatar(tg_user_id):
    if not session.get("user"):
        return ("", 401)
    if not BOT_TOKEN or tg_user_id <= 0:
        return ("", 404)
    now = time.time()
    cached = _AVATAR_CACHE.get(tg_user_id)
    if cached and cached[0] > now:
        if cached[1]:
            return Response(
                cached[1],
                mimetype=cached[2],
                headers={"Cache-Control": "private, max-age=21600"},
            )
        return ("", 404)
    try:
        photos_url = (
            "https://api.telegram.org/bot" + BOT_TOKEN + "/getUserProfilePhotos?"
            + urllib.parse.urlencode({"user_id": tg_user_id, "limit": 1})
        )
        with urllib.request.urlopen(photos_url, timeout=4) as r:
            pdata = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
        photos = (pdata.get("result") or {}).get("photos") or []
        if not photos or not photos[0]:
            _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
            return ("", 404)
        sizes = photos[0]
        # Prefer medium small avatar (~160px) if available, otherwise smallest
        pick = sizes[0] if len(sizes) == 1 else sizes[min(1, len(sizes) - 1)]
        file_id = pick.get("file_id") or ""
        if not file_id:
            _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
            return ("", 404)
        file_url = (
            "https://api.telegram.org/bot" + BOT_TOKEN + "/getFile?"
            + urllib.parse.urlencode({"file_id": file_id})
        )
        with urllib.request.urlopen(file_url, timeout=4) as r:
            fdata = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
        fpath = str((fdata.get("result") or {}).get("file_path") or "").lstrip("/")
        if not fpath or ".." in fpath:
            _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
            return ("", 404)
        safe_path = urllib.parse.quote(fpath, safe="/")
        dl_url = "https://api.telegram.org/file/bot" + BOT_TOKEN + "/" + safe_path
        with urllib.request.urlopen(dl_url, timeout=5) as r:
            raw = r.read(512 * 1024)
            mime = r.headers.get_content_type() or "image/jpeg"
            if not mime.startswith("image/"):
                mime = "image/jpeg"
        if not raw:
            _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
            return ("", 404)
        if len(_AVATAR_CACHE) > 200:
            _AVATAR_CACHE.clear()
        _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_OK, raw, mime)
        return Response(
            raw,
            mimetype=mime,
            headers={"Cache-Control": "private, max-age=21600"},
        )
    except Exception:
        _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
        return ("", 404)


@app.route("/favicon.ico")
def api_favicon():
    logo = Path(__file__).resolve().parents[1] / "static" / "images" / "kurtex-logo.png"
    if logo.exists():
        return send_file(logo, mimetype="image/png", max_age=86400)
    return ("", 204)


@app.route("/api/my_profile")
def api_my_profile():
    if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
    try:
        user  = session["user"]
        name  = user.get("first_name","")
        uname = norm_uname(user.get("username",""))
        cases = load_cases()
        dup_names = _duplicate_user_names()
        my_cases = [c for c in cases if matches_agent(c, user, duplicate_names=dup_names)]
        today = today_str(); wk = week_start_str()
        tc = [c for c in my_cases if case_local_date(c) == today]
        wc = [c for c in my_cases if case_local_date(c) >= wk]
        total  = len(my_cases)
        done   = sum(1 for c in my_cases if c.get("status") == "done")
        missed = sum(1 for c in my_cases if c.get("status") == "missed")
        rt     = [c["response_secs"] for c in my_cases if c.get("response_secs") is not None]
        avg    = int(sum(rt)/len(rt)) if rt else 0
        recent = sorted(my_cases, key=lambda c: c.get("opened_at",""), reverse=True)[:10]
        return jsonify({
            "id": user.get("id", ""),
            "name": name, "username": uname, "role": user.get("role","agent"),
            "total": total, "done": done, "missed": missed,
            "avg_resp": fmt_secs(avg), "rate": round(done/total*100) if total else 0,
            "today_total": len(tc), "today_done": sum(1 for c in tc if c.get("status")=="done"),
            "week_total":  len(wc), "week_done":  sum(1 for c in wc if c.get("status")=="done"),
            "recent": [serialize_case(c) for c in recent],
        })
    except DataUnavailable:
        raise
    except Exception as e:
        logger.error(f"api_my_profile error: {e}")
        return jsonify({"error": "Unable to load data. Please retry."}), 500


from api.routes.reports import register as _register_reports
from api.routes.report_pdf import register as _register_report_pdf
from backend.core.report_narrative import _clean_report_str, _pdf_esc, _build_deterministic_report_narrative
(_compute_report_data, api_report, api_report_ai_draft, api_export) = _register_reports(app, logger, DataUnavailable, lambda: load_cases(), lambda v: valid_date(v), lambda *args: top_units_for(*args), lambda v: csv_cell(v), lambda: today_str(), lambda: week_start_str(), lambda: month_start_str(), lambda c: case_local_date(c), lambda v: fmt_secs(v), lambda c: serialize_case(c), lambda: chicago_now(), lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN), lambda *args, **kwargs: _cf_ai(*args, **kwargs), agent_person=lambda c: agent_person(c))
api_report_pdf = _register_report_pdf(app, logger, DataUnavailable, lambda *args: _compute_report_data(*args), lambda: chicago_now())


@app.route("/api/ai/fleet-knowledge",methods=["GET","POST"])
def api_fleet_knowledge():
    if not session.get("user"):return jsonify(error="unauthorized"),401
    if not _ai_is_trainer():return jsonify(error="forbidden"),403
    if request.method=="POST":
        result=fleet_knowledge_store.ingest_cases([c for c in load_cases() if not is_testing(c)])
        return jsonify(ok=True,stats=fleet_knowledge_store.stats(),**result)
    return jsonify(fleet_knowledge_store.stats())

@app.route("/api/ai/fleet-knowledge/import-csv",methods=["POST"])
def api_fleet_knowledge_csv():
    if not session.get("user"):return jsonify(error="unauthorized"),401
    if not _ai_is_trainer():return jsonify(error="forbidden"),403
    upload=request.files.get("file")
    if not upload or not (upload.filename or "").lower().endswith(".csv"):return jsonify(error="Choose a CSV file."),400
    raw=upload.read(25*1024*1024+1)
    if len(raw)>25*1024*1024:return jsonify(error="CSV is larger than 25 MB."),413
    try:text=raw.decode("utf-8-sig")
    except UnicodeDecodeError:return jsonify(error="CSV must be UTF-8 encoded."),400
    rows=[]
    for row in csv.DictReader(io.StringIO(text)):
        # Accept both Kurtex full export field names and the older friendly headers.
        normalized={str(k or "").strip():v for k,v in row.items()}
        aliases={"ID":"id","Reported By":"driver_name","Group":"group_name","Assigned To":"agent_name",
          "Status":"status","Opened":"opened_at","Closed":"closed_at","Description":"description","Notes":"notes"}
        for old,new_key in aliases.items():
            if old in normalized and new_key not in normalized:normalized[new_key]=normalized[old]
        for key in ("report_data","media"):
            if isinstance(normalized.get(key),str) and normalized[key].strip().startswith(("{","[")):
                try:normalized[key]=json.loads(normalized[key])
                except Exception:pass
        if normalized.get("id"):rows.append(normalized)
    result=fleet_knowledge_store.ingest_cases(rows)
    return jsonify(ok=True,rows=len(rows),stats=fleet_knowledge_store.stats(),**result)


# в”Ђв”Ђ HTML pages в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ


from api.routes.fleet_analytics import register as _register_fleet_analytics
(api_trends, api_comparison, api_fleet_intelligence) = _register_fleet_analytics(app, logger, DataUnavailable, lambda: DATA_DIR, lambda: load_cases(), lambda v: fmt_dt(v), lambda c: case_local_date(c), lambda c: is_testing(c), lambda: chicago_now())


@app.route("/login")
def login():
    from backend.storage.user_store import get_user
    from backend import web_remember_grants
    grants = _web_remember_grants()
    accounts = []
    for uid in _remembered_web_accounts():
        stored = get_user(uid)
        if stored:
            accounts.append({"id": uid, "name": stored.get("name") or stored.get("username") or "Telegram account", "username": stored.get("username") or "",
                             "trusted": web_remember_grants.active(DATA_DIR, uid, grants.get(str(uid)))})
    csrf = session.get("web_login_csrf") or secrets.token_urlsafe(32)
    session["web_login_csrf"] = csrf
    from backend.web_login_flow import select_login_view
    view, method, selected = select_login_view(
        accounts, request.args.get("account", ""), request.args.get("method", ""),
        switch=request.args.get("switch") == "1",
    )
    return render_template("telegram_login.html", bot_username=get_bot_username(), error=request.args.get("error"),
                           accounts=accounts, csrf=csrf, view=view, selected=selected, method=method)

@app.route("/")
def index():
    # The API service redirects users to the separately deployed frontend.
    target = os.getenv("DESKTOP_PUBLIC_URL", "").strip().rstrip("/")
    if target.startswith("https://"):
        return redirect(target)
    return jsonify({"service": "kurtex-bot-api", "status": "running"})


from api import legacy_runtime as _legacy_runtime


def stop_api_server():
    return _legacy_runtime.stop_api_server()


def run_api_server():
    import sys
    return _legacy_runtime.run_api_server(sys.modules[__name__])


def start_api_thread():
    import sys
    return _legacy_runtime.start_api_thread(sys.modules[__name__])


# в”Ђв”Ђ Operations intelligence: recurring issues, similarity, knowledge в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ
from api.routes.operational_intelligence import register as _register_operational_intelligence
(_case_search_text, _terms, api_recurring_problems, api_similar_cases, api_part_cases) = _register_operational_intelligence(app, logger, lambda: load_cases(), lambda value: fmt_dt(value), lambda case: serialize_case(case), is_testing=lambda c: is_testing(c))


KNOWLEDGE_FILE=DATA_DIR/"knowledge_notes.json"
from api.routes.knowledge_notes import register as _register_knowledge_notes
(_knowledge_notes_store, _read_knowledge, api_knowledge_notes, api_knowledge_note_item) = _register_knowledge_notes(app, lambda: DATA_DIR, lambda: KNOWLEDGE_FILE, lambda: chicago_now())


register_learning_routes(app,learning_store,chat_store,_ai_user_key,_ai_is_trainer,load_cases,is_testing,ai_serialized)


# в”Ђв”Ђ Shifts management & operational bot APIs в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ

_SHIFT_TIMEZONES = [
    "America/Chicago",
    "America/New_York",
    "America/Denver",
    "America/Los_Angeles",
    "Europe/Chisinau",
    "UTC",
]


def _shifts_actor(*, write: bool = False):
    from backend.storage.user_store import get_user
    user = session.get("user")
    if not user:
        return None, (jsonify({"error": "Sign in required."}), 401)
    if write:
        token = session.get("workspace_csrf", "")
        if not getattr(g, "mobile_authenticated", False) and (
            not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", ""))
        ):
            return None, (jsonify({"error": "Reload the page before updating shifts."}), 403)
    stored = get_user(user["id"])
    if not stored:
        return None, (jsonify({"error": "Access denied."}), 403)
    role = _website_role(stored.get("role"))
    perms = _load_role_permissions().get(role, [])
    if write:
        if role not in ("developer", "super_admin"):
            return None, (jsonify({"error": "Only managers or developers can configure shifts."}), 403)
    elif role not in ("developer", "super_admin") and not any(p in perms for p in ("shifts", "agents", "cases")):
        return None, (jsonify({"error": "Access denied."}), 403)
    return {**stored, "id": int(user["id"]), "role": role}, None


def _shifts_payload(actor):
    from backend.storage import shift_store, user_store
    from backend.core import shift_manager
    state = shift_store.get_on_shift_state()
    on_duty_set = set(state["on_duty_user_ids"])
    user_shift_map: dict[int, list[str]] = {}
    for s in state["shifts"]:
        for uid in s.get("user_ids") or []:
            user_shift_map.setdefault(uid, []).append(s["id"])
    users_out = []
    for u in sorted(
        user_store.get_all_user_dicts(),
        key=lambda x: ((x.get("name") or "").casefold(), x["id"]),
    ):
        if u.get("role") not in ("agent", "super_admin"):
            continue
        users_out.append({
            "id": u["id"],
            "name": u["name"],
            "username": u.get("username", ""),
            "role": u["role"],
            "shift_ids": user_shift_map.get(u["id"], []),
            "on_duty": u["id"] in on_duty_set,
        })
    return {
        "shifts": state["shifts"],
        "users": users_out,
        "active_shift_ids": [s["id"] for s in state["active_shifts"]],
        "on_duty_user_ids": state["on_duty_user_ids"],
        "current_shift_name": shift_manager.get_current_shift_name(),
        "using_fallback": state["using_fallback"],
        "has_configured_shifts": state["has_configured_shifts"],
        "can_manage": actor["role"] in ("developer", "super_admin"),
        "server_time_chicago": chicago_now().strftime("%Y-%m-%d %H:%M %Z"),
        "timezones": _SHIFT_TIMEZONES,
    }


from api.routes.shifts import register as _register_shifts
api_shifts, api_shift_item, api_shift_user_assignments, api_shifts_on_duty = _register_shifts(app, _shifts_actor, _shifts_payload, chicago_now)

from api.routes.bot_operations import register as _register_bot_operations
(api_bot_health, api_agent_cases_fast) = _register_bot_operations(app, lambda: DATA_DIR, lambda role: _website_role(role), lambda case: serialize_case(case))


from api.routes.support import register as _register_support
(_feedback_actor, _feedback_thread_access, _feedback_csrf_error, api_dashboard_support_insights, api_dashboard_release_notes, api_support_private_notes, api_support_private_note_update, api_support_private_note_file, api_bot_feedback_messages, api_bot_feedback_media, api_bot_feedback_list, api_bot_feedback_item) = _register_support(app, logger, lambda: DATA_DIR, lambda role: _website_role(role), lambda: _current_allowed_pages(), lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN), lambda *args, **kwargs: _cf_ai(*args, **kwargs), lambda: BOT_TOKEN)

# The reporter's own side: unread, reopen, edit, withdraw, known problems.
from api.routes.my_reports import register as _register_my_reports
api_bot_feedback_mine = _register_my_reports(app, lambda: _feedback_csrf_error(), lambda: _user_chats(), _website_role, logger)


def _home_lanes():
    from backend.storage import board_order
    return (board_order.read_lane_labels(DATA_DIR), set(board_order.read_deleted_builtin_lanes(DATA_DIR)),
            board_order.read_custom_lanes(DATA_DIR), board_order.BUILTIN_STAGE_NAMES)


def _home_shift():
    from backend.core import shift_manager
    from backend.storage import shift_store
    state = shift_store.get_on_shift_state()
    return {"name": shift_manager.get_current_shift_name() if state["active_shifts"] else "",
            "people": [{"id": str(u["id"]), "name": str(u.get("name") or u.get("username") or "")} for u in state["on_duty_users"]]}


from api.routes.home_overview import register as _register_home_overview
from backend.storage.case_store import is_maintenance_report as _is_maintenance_report
api_home_overview = _register_home_overview(
    app, logger, scope=lambda: str(DATA_DIR), allowed_pages=lambda: _current_allowed_pages(),
    versions=lambda: [kurtex_db.get_version(key, DATA_DIR) for key in ("cases_version", "users_version")],
    load_cases=lambda: load_cases(), is_testing=lambda case: is_testing(case), maintenance_report=_is_maintenance_report,
    lanes=_home_lanes, roster=lambda: _agent_roster(), agent_person=lambda case, roster: agent_person(case, roster),
    now=lambda: chicago_now(), date_of=lambda value: chicago_date_str(value), timestamp=lambda value: _home_timestamp(value),
    case_date=lambda case: case_local_date(case), shift=_home_shift)


def _smart_lists_actor(*, write: bool = False, manager: bool = False):
    from backend.storage.user_store import get_user
    actor = session.get("user") or {}
    if not actor.get("id"):
        return None, (jsonify({"error": "Sign in required"}), 401)
    if write:
        token = session.get("workspace_csrf", "")
        if not getattr(g, "mobile_authenticated", False) and (
            not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", ""))
        ):
            return None, (jsonify({"error": "Invalid CSRF token"}), 403)
    stored = get_user(actor["id"])
    if not stored:
        return None, (jsonify({"error": "Session not authorized"}), 403)
    role = _website_role(stored.get("role"))
    perms = _load_role_permissions().get(role, [])
    if "cases" not in perms and role not in ("developer", "super_admin"):
        return None, (jsonify({"error": "Cases access required"}), 403)
    is_manager = role in ("developer", "super_admin", "manager", "admin", "administrator", "owner")
    if manager and not is_manager:
        return None, (jsonify({"error": "Manager access required"}), 403)
    return {"id": str(actor["id"]), "manager": is_manager, "name": str(stored.get("name") or actor.get("name") or stored.get("username") or actor.get("username") or actor["id"])}, None


from api.routes.smart_lists import register as _register_smart_lists
api_smart_lists, api_smart_list, api_smart_list_entries, api_smart_lists_history, api_smart_lists_bulk = _register_smart_lists(app, _smart_lists_actor)

from api.routes.fleet_sheets import register as register_fleet_sheets
register_fleet_sheets(app, _smart_lists_actor)


def _team_schedule_actor(*, write: bool = False):
    from backend.storage.user_store import get_user
    actor = session.get("user") or {}
    if not actor.get("id"):
        return None, (jsonify({"error": "Sign in required"}), 401)
    if write:
        token = session.get("workspace_csrf", "")
        if not getattr(g, "mobile_authenticated", False) and (
            not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", ""))
        ):
            return None, (jsonify({"error": "Invalid CSRF token"}), 403)
    stored = get_user(actor["id"])
    if not stored:
        return None, (jsonify({"error": "Session not authorized"}), 403)
    role = _website_role(stored.get("role"))
    if role not in ("developer", "super_admin", "manager", "admin", "administrator", "owner"):
        return None, (jsonify({"error": "Manager or developer access required"}), 403)
    return {
        "id": str(actor["id"]),
        "role": role,
        "name": str(stored.get("name") or actor.get("name") or stored.get("username") or actor.get("username") or actor["id"]),
    }, None


from api.routes.team_schedule import register as _register_team_schedule
api_team_schedule_overview, api_team_schedule_create_block, api_team_schedule_modify_block = _register_team_schedule(
    app, _team_schedule_actor, chicago_now
)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_api_server()
