"""Standalone PostgreSQL Telegram process with explicit cutover prerequisites."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import os
import re
import threading
import time
from types import SimpleNamespace

import psycopg

from backend.infrastructure.postgres import Postgres, validate_url
from backend.infrastructure.postgres_active_alerts import PostgresActiveAlerts
from backend.infrastructure.postgres_auth_state import PostgresAuthState
from backend.infrastructure.postgres_case_lifecycle import PostgresCaseLifecycle
from backend.infrastructure.postgres_roster import PostgresRoster
from backend.infrastructure.postgres_telegram_sessions import PostgresTelegramSessions
from backend.infrastructure.postgres_workspace import is_maintenance_report

logger = logging.getLogger(__name__)


@contextmanager
def polling_lock(url, bot_id, *, private_only=True):
    """Use a dedicated session so a pooled connection cannot release the polling lock."""
    if not isinstance(bot_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", bot_id):
        raise ValueError("A valid Telegram bot identifier is required")
    with psycopg.connect(
        validate_url(url, private_only), autocommit=True, connect_timeout=5,
        options="-c statement_timeout=3000",
    ) as conn:
        result = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
            ("kurtex:telegram-poller:" + bot_id,),
        ).fetchone()
        if result != (True,):
            raise RuntimeError("Another Telegram poller holds the PostgreSQL lock")
        yield conn


def postgres_services(pg, import_id):
    if not isinstance(import_id, str) or not re.fullmatch(r"[a-f0-9]{32}", import_id):
        raise ValueError("Verified Telegram import identifier is required")
    cases = "kurtex_domain_" + import_id
    core = "kurtex_core_" + import_id
    auxiliary = "kurtex_aux_" + import_id
    return SimpleNamespace(
        import_id=import_id,
        lifecycle=PostgresCaseLifecycle(pg, cases, core, is_maintenance_report=is_maintenance_report),
        alerts=PostgresActiveAlerts(pg, import_id),
        roster=PostgresRoster(pg, core),
        tokens=PostgresAuthState(pg, auxiliary),
        sessions=PostgresTelegramSessions(pg, auxiliary),
    )


def verify_activation(pg, import_id, manifest, session_checksum):
    """Require the final reconciled database, excluding every retained rehearsal copy."""
    for value in (manifest, session_checksum):
        if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
            raise ValueError("Verified PostgreSQL and Telegram session checksums are required")
    services = postgres_services(pg, import_id)
    with pg.transaction(read_only=True) as conn:
        database_name = conn.execute("SELECT current_database() AS name").fetchone()["name"]
        if database_name != "kurtex_live_" + import_id:
            raise RuntimeError("The Telegram bot requires the final Kurtex database")
        row = conn.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1").fetchone()
        report = row["report"] if row else {}
        if not isinstance(report, dict) or (
            report.get("database") != database_name
            or report.get("import_id") != import_id
            or report.get("manifest_sha256") != manifest
            or any(report.get(check) is not True for check in (
                "application_ready", "write_frozen", "exact_rows_verified",
                "financial_cents_match", "external_attachments_verified",
            ))
        ):
            raise RuntimeError("The final Kurtex migration gates are incomplete")
        if conn.execute("SHOW default_transaction_read_only").fetchone()["default_transaction_read_only"] != "off":
            raise RuntimeError("The final Kurtex database must accept writes")
    if services.sessions.assert_ready()["source_sha256"] != session_checksum:
        raise RuntimeError("The Telegram session import does not match the final snapshot")
    return services


def build_postgres_application(services, **options):
    from bot import build_application
    from bot_app.postgres_persistence import PostgresPersistence
    from bot_app.storage import bind_native

    services.sessions.assert_ready()
    bind_native(services)
    app = build_application(PostgresPersistence(services.sessions), **options)
    # The standalone process reports readiness from the polling lease.
    app.bot_data["heartbeat_writer"] = lambda _username: None
    return app


def main():
    from backend.infrastructure.maintenance import require_writers_enabled
    require_writers_enabled()
    if os.environ.get("KURTEX_RUNTIME") != "telegram-postgres" or os.environ.get("RAILWAY_SERVICE_NAME") != "kurtex-telegram":
        raise RuntimeError("Explicit standalone Telegram service configuration required")
    if os.environ.get("DATABASE_URL"):
        raise RuntimeError("Use the verified Kurtex PostgreSQL connection")
    url = os.environ["KURTEX_DATABASE_URL"]
    bot_id = os.environ["BOT_TOKEN"].partition(":")[0]

    from bot import post_init, post_stop

    ready = {"lease_checked_at": 0.0}

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/health/ready":
                self.send_error(404)
                return
            checked = ready["lease_checked_at"]
            ok = checked > 0 and time.monotonic() - checked < 8
            body = b'{"ready":true}' if ok else b'{"ready":false}'
            self.send_response(200 if ok else 503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    from backend.infrastructure.native_release_gate import verify_release
    with Postgres(url, private_only=True) as pg, polling_lock(url, bot_id) as lease:
        verify_release(pg, os.environ['KURTEX_NATIVE_IMPORT_ID'], os.environ['KURTEX_FINAL_MANIFEST_SHA256'], os.environ['RAILWAY_GIT_COMMIT_SHA'])
        services = verify_activation(
            pg, os.environ["KURTEX_NATIVE_IMPORT_ID"], os.environ["KURTEX_FINAL_MANIFEST_SHA256"],
            os.environ["KURTEX_TELEGRAM_SESSION_SHA256"],
        )

        async def monitor(application):
            while True:
                try:
                    await asyncio.to_thread(lambda: lease.execute("SELECT 1").fetchone())
                except psycopg.Error:
                    ready["lease_checked_at"] = 0.0
                    logger.error("PostgreSQL polling lock connection lost")
                    application.stop_running()
                    return
                ready["lease_checked_at"] = time.monotonic() if application.running and application.updater.running else 0.0
                await asyncio.sleep(2)

        async def on_init(application):
            await post_init(application)
            application.bot_data["polling_lease_task"] = asyncio.create_task(monitor(application))

        async def on_stop(application):
            ready["lease_checked_at"] = 0.0
            task = application.bot_data.pop("polling_lease_task", None)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await post_stop(application)

        app = build_postgres_application(services, on_init=on_init, on_stop=on_stop, on_shutdown=None)
        with ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Health) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                app.run_polling(drop_pending_updates=False, timeout=10, bootstrap_retries=0)
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    main()
