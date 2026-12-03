"""Boot the isolated staging bot; refuse any other environment."""
import os
import runpy
from backend.storage.user_store import get_user, add_user, edit_role

def main():
    if (os.environ.get("RAILWAY_PROJECT_ID"), os.environ.get("RAILWAY_ENVIRONMENT_ID"), os.environ.get("DATA_DIR")) != ("b34e4565-81c2-4626-acd4-8437ef1dc77f", "2af7bf16-bac3-463f-a080-1fbd2148ee22", "/app/data"):
        raise RuntimeError("Refusing staging startup outside isolated project")
    uid = int(os.environ["STAGING_DEVELOPER_ID"])
    drivers = int(os.environ["DRIVER_GROUP_ID"])
    reports = int(os.environ["REPORTS_GROUP_ID"])
    if uid <= 0:
        raise RuntimeError("STAGING_DEVELOPER_ID must be positive")
    if drivers >= 0:
        raise RuntimeError("DRIVER_GROUP_ID must be a negative Telegram group ID")
    if reports >= 0:
        raise RuntimeError("REPORTS_GROUP_ID must be a negative Telegram group ID")
    if drivers == reports:
        raise RuntimeError("Staging requires distinct driver and report groups")
    if not os.environ.get("BOT_TOKEN") or not os.environ.get("BOT_USERNAME"):
        raise RuntimeError("BOT_TOKEN or BOT_USERNAME is missing")
    # A core PostgreSQL startup is an explicit cutover, not a dual-write mode.
    if os.getenv("KURTEX_CORE_STORAGE") == "postgres":
        import json
        from scripts.postgres_core_cutover import initialize
        result = initialize("/app/data")
        print("POSTGRES_CORE_READY " + json.dumps(result), flush=True)
        from backend.database.migrations import apply_migrations
        print("POSTGRES_CORE_UPGRADES " + json.dumps(apply_migrations()), flush=True)
    elif os.getenv("KURTEX_RUNTIME_DATABASE_URL"):
        from backend.storage.postgres_runtime import pool as runtime_pool
        with runtime_pool().connection() as conn:
            if conn.execute("SELECT to_regclass('kurtex_core.migration_receipt')").fetchone()[0]:
                raise RuntimeError("Refusing SQLite fallback after PostgreSQL core cutover")
    existing = get_user(uid)
    if not (edit_role(uid, "developer") if existing else add_user(uid, "Staging Developer", "", "developer")):
        raise RuntimeError("Developer bootstrap failed")
    print("Staging developer bootstrap successful; starting Telegram polling", flush=True)
    # Normal staging startup must never create synthetic cases or agents.
    # Load-test fixtures are explicit isolated test commands, not startup hooks.
    if os.getenv("STAGING_CLEANUP_GENERATED_CASES") == "1" and os.getenv("KURTEX_CORE_STORAGE") != "postgres":
        # Explicit staging maintenance action; backup verification must succeed
        # before any generated case rows are deleted.
        import json
        from scripts.cleanup_staging_fixtures import run as cleanup
        print("STAGING_CLEANUP_RESULT " + json.dumps(cleanup(apply=True)), flush=True)
    if os.getenv("KURTEX_RUNTIME_DATABASE_URL"):
        from backend.storage.postgres_auth import initialize
        initialize("/app/data")
        print("PostgreSQL authentication runtime initialized", flush=True)
    if os.getenv("KURTEX_AUX_STORAGE") == "postgres":
        import json
        from backend.storage.postgres_aux import initialize, SPECS
        for schema in SPECS:
            counts = initialize(schema, "/app/data")
            print("POSTGRES_AUX_READY " + json.dumps({"schema": schema, "counts": counts}), flush=True)
    if os.getenv("KURTEX_PARTS_DATABASE_URL"):
        from backend.storage.postgres_parts_catalog import pool
        pool()
        print("PostgreSQL Parts Manual catalog initialized", flush=True)
    if os.getenv("KURTEX_CORE_STORAGE") == "postgres":
        if os.getenv("KURTEX_AUX_STORAGE") != "postgres" or not os.getenv("KURTEX_RUNTIME_DATABASE_URL") or not os.getenv("KURTEX_PARTS_DATABASE_URL"):
            raise RuntimeError("PostgreSQL-only runtime requires all database stores configured")
        if os.getenv("KURTEX_PHASE2_RECOVERY_CLEANUP") == "1":
            try:
                import json
                from scripts.phase2_recovery_cleanup import run
                print("PHASE2_RECOVERY_CLEANUP " + json.dumps(run()), flush=True)
            except Exception as exc:
                # Transaction rolled back; do not block normal staging service.
                print("PHASE2_RECOVERY_CLEANUP_FAILED " + type(exc).__name__, flush=True)
        import sys
        def reject_sqlite(event, args):
            if event == "sqlite3.connect":
                raise RuntimeError("SQLite runtime connections are disabled after PostgreSQL cutover")
        sys.addaudithook(reject_sqlite)
        print("PostgreSQL-only runtime guard enabled", flush=True)
    if os.getenv("KURTEX_PHASE2_API_SMOKE") == "1":
        try:
            import json
            from scripts.phase2_api_smoke import run
            print("PHASE2_API_SMOKE " + json.dumps(run()), flush=True)
        except Exception as exc:
            print("PHASE2_API_SMOKE_FAILED " + type(exc).__name__, flush=True)
    if os.getenv("KURTEX_CORE_STORAGE") == "postgres":
        from scripts.runtime_supervisor import main as supervise
        supervise()
    else:
        runpy.run_module("bot", run_name="__main__")

if __name__ == "__main__":
    main()
