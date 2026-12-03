"""API runtime configuration, readiness and request telemetry.

No Telegram polling, storage initialization or network calls at import time.
The current single-worker policy preserves process-local coordination until
distributed locks, presence and job handling have been migrated.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import time
import uuid

from flask import g, jsonify, request, session
from werkzeug.exceptions import HTTPException

_REQUIRED_SCHEMAS = (
    "kurtex_core.migration_receipt", "kurtex_runtime.migrations",
    "kurtex_lists.migration_receipt", "kurtex_ai_chats.migration_receipt",
    "kurtex_learning.migration_receipt", "kurtex_knowledge.migration_receipt",
    "kurtex_ai_budget.migration_receipt", "kurtex_catalog.parts",
)
_guard_installed = False


def _integer(env, key, default, minimum, maximum):
    raw = env.get(key) or str(default)
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise RuntimeError(f"{key} must be an integer") from None
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{key} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class RuntimeSettings:
    data_dir: Path
    port: int
    threads: int
    timeout: int
    graceful_timeout: int
    postgres_only: bool

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        postgres = env.get("KURTEX_CORE_STORAGE") == "postgres"
        if postgres:
            if env.get("KURTEX_AUX_STORAGE") != "postgres":
                raise RuntimeError("PostgreSQL auxiliary storage required")
            for key in ("KURTEX_RUNTIME_DATABASE_URL", "KURTEX_PARTS_DATABASE_URL"):
                if not (env.get(key) or "").strip():
                    raise RuntimeError(f"{key} is required")
        port_env = {"PORT": env.get("PORT") or env.get("API_PORT") or env.get("DASHBOARD_PORT") or "8080"}
        return cls(
            Path(env.get("DATA_DIR") or "/app/data"),
            _integer(port_env, "PORT", 8080, 1, 65535),
            _integer(env, "KURTEX_API_THREADS", 32, 4, 64),
            _integer(env, "KURTEX_API_TIMEOUT", 120, 30, 300),
            _integer(env, "KURTEX_API_GRACEFUL_TIMEOUT", 25, 5, 60),
            postgres,
        )

    def gunicorn_command(self):
        return [
            sys.executable, "-m", "gunicorn", "api.app:app",
            "--bind", f"0.0.0.0:{self.port}",
            "--worker-class", "gthread", "--workers", "1",
            "--threads", str(self.threads), "--timeout", str(self.timeout),
            "--graceful-timeout", str(self.graceful_timeout),
        ]


def install_postgres_guard(settings):
    """Install in each process, including exec'd Gunicorn workers.

    Audit hooks are process-local; the staging bootstrap's hook alone does
    not survive a subprocess exec. Only call after offline migrations finish.
    """
    global _guard_installed
    if not settings.postgres_only or _guard_installed:
        return
    def reject(event, args):
        if event == "sqlite3.connect":
            raise RuntimeError("SQLite connections disabled in PostgreSQL API runtime")
    sys.addaudithook(reject)
    _guard_installed = True


def postgres_ready(settings):
    if not settings.postgres_only:
        return False
    from backend.storage.postgres_runtime import pool
    with pool().connection(timeout=3) as conn, conn.transaction():
        conn.execute("SET LOCAL statement_timeout = '2000ms'")
        conn.execute("SET LOCAL lock_timeout = '1000ms'")
        for relation in _REQUIRED_SCHEMAS:
            if conn.execute("SELECT to_regclass(%s)", (relation,)).fetchone()[0] is None:
                return False
        for relation in _REQUIRED_SCHEMAS:
            if relation.endswith(".migration_receipt"):
                # Only names from the immutable internal allowlist above.
                if not conn.execute("SELECT 1 FROM " + relation + " WHERE version=1").fetchone():
                    return False
        if not conn.execute("SELECT 1 FROM kurtex_runtime.migrations WHERE name='auth-v1'").fetchone():
            return False
        if not conn.execute("SELECT 1 FROM kurtex_runtime.migrations WHERE name='sso-v1'").fetchone():
            return False
        from backend.database.migrations import migrations_ready
        return migrations_ready(conn)


def register_runtime(app, settings, *, readiness=postgres_ready):
    """Preserve existing API timing semantics, add safe request correlation."""
    @app.before_request
    def request_context():
        g.kurtex_request_id = uuid.uuid4().hex
        if request.path.startswith("/api/"):
            g.kurtex_dashboard_started = time.perf_counter()

    @app.before_request
    def refresh_authenticated_identity():
        # Public exchange endpoints authenticate using a separate signed
        # one-time credential; ordinary API sessions must remain authorized.
        if not settings.postgres_only or not request.path.startswith("/api/") or request.path == "/api/web/exchange":
            return None
        user = session.get("user")
        if not user:
            return None
        from backend.storage.user_store import get_user
        uid = user.get("id") if isinstance(user, dict) else None
        try:
            stored = get_user(uid) if uid is not None else None
        except Exception:
            app.logger.exception("Unable to verify request identity")
            return jsonify(error="Identity service temporarily unavailable", request_id=g.kurtex_request_id), 503
        if not stored or stored.get("role") not in ("developer", "super_admin", "manager", "admin", "agent"):
            session.pop("user", None)
            return jsonify(error="Account no longer authorized", request_id=g.kurtex_request_id), 403
        if user.get("role") != stored["role"]:
            session["user"] = {**user, "role": stored["role"]}

    @app.before_request
    def validate_json_envelope():
        if request.method not in ("POST", "PUT", "PATCH", "DELETE") or not request.path.startswith("/api/"):
            return None
        if request.is_json and not isinstance(request.get_json(silent=True), dict):
            return jsonify(error="Expected a valid JSON object", request_id=g.kurtex_request_id), 400

    @app.errorhandler(HTTPException)
    def http_error(error):
        if not request.path.startswith("/api/"):
            return error
        response = error.get_response()
        response.set_data(json.dumps({"error": error.name, "request_id": getattr(g, "kurtex_request_id", None)}))
        response.content_type = "application/json"
        return response

    @app.after_request
    def request_telemetry(response):
        request_id = getattr(g, "kurtex_request_id", None)
        if request_id:
            response.headers["X-Request-ID"] = request_id
        started = getattr(g, "kurtex_dashboard_started", None)
        if started is not None:
            ms = max(0.0, (time.perf_counter() - started) * 1000.0)
            response.headers["Server-Timing"] = f"kurtex;dur={ms:.1f}"
            if ms >= 250 or response.status_code >= 500:
                app.logger.warning(json.dumps({
                    "event": "api_latency", "request_id": request_id,
                    "route": request.url_rule.rule if request.url_rule else "unmatched",
                    "method": request.method, "status": response.status_code,
                    "duration_ms": round(ms, 1), "streamed": response.is_streamed,
                }))
        return response

    @app.route("/health", methods=["GET"])
    def runtime_liveness():
        return jsonify(status="ok")

    @app.route("/ready", methods=["GET"])
    def runtime_readiness():
        try:
            ready = readiness(settings)
        except Exception as exc:
            app.logger.warning("API readiness failed: %s", type(exc).__name__)
            ready = False
        return jsonify(status="ready" if ready else "not_ready"), 200 if ready else 503
