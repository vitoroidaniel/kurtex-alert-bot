# Kurtex 2.0 — pinned production configuration (not applied)

Prepared 2026-12-11. This is a deployment plan, not authorization to open traffic. The backend SHA must be refreshed to the final green release SHA after this document is committed. Do not use the retained candidate as production.

## Rollback anchors

All three repositories have branch `backup/pre-kurtex-2-cutover-2026-12-11` at the actual deployed commits:
- backend: 667184dee313f89e61c5c0b66ff2b1dd9385803e; Railway deployment dfad3554-8fde-4f24-af6c-bec1ee89505f.
- desktop/live board: 0bfb9872d625a28ff934e0c5f84915e3c671e7ed; deployments 0e6445cd-1400-416b-a922-2e9f217ff409 and a81f858e-6256-407c-9c6e-c447036a14cf.
- mobile: f7359cc49f83e0d42948fab3624a059d820585c5; deployment e33aeb3d-7ba9-49c3-95fd-64adc5bfb88d.

Keep the original bot volume at /app/data and mobile volume at /data. Retain all prior deploy settings and secret references privately. Branches do not protect data. Before the first native business write only, a rollback can return to the verified frozen SQLite snapshot. After any accepted native write, do not re-enable legacy writers; use PostgreSQL recovery.

## Planned services and controls

| Service | Source / entrypoint | Health | Conditions |
|---|---|---|---|
| kurtex-alert-bot (legacy) | backup_start.py with maintenance flag on | /health/maintenance | old deployment drained, volume retained, no polling |
| kurtex-api | integration release SHA; gunicorn 'backend.infrastructure.native_api_runtime:create_app()' --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 150 | /health/ready | exact final release evidence; no legacy writer credentials |
| kurtex-telegram (new) | same backend SHA; python -m bot_app.postgres_runtime | /health/ready | single poller; imported conversation checksum; same release gate |
| kurtex-worker | same backend SHA; python -m backend.infrastructure.independent_runtime | /health/ready | enable native business workers only after approved write activation |
| kurtex-desktop | main | /health | KURTEX_APP_MODE unset; keep 503 until cutover approval |
| kurtex-live-board | same desktop commit | /health | KURTEX_APP_MODE=live-board; keep 503 until cutover approval |
| kurtex-mobile | main, once it holds the PostgreSQL push storage (`push_postgres.py`) | /health | KURTEX_PUSH_ENGINE=postgres only after the push import; /data is retained |
| kurtex-admin | main, once it holds `control/database.py` | /health | its own database `kurtex_admin` (ADMIN_DATABASE_URL), set up before the business cutover, see its README |

All native database URLs must point to the final kurtex_live_<import-id> database using restricted role credentials, not the archive administrator or retained rehearsal connection. Runtime values are supplied via Railway secret references, never committed.

### Native API variables

- KURTEX_RUNTIME=native-api-production; KURTEX_DATABASE_URL; KURTEX_NATIVE_IMPORT_ID; KURTEX_FINAL_MANIFEST_SHA256; RAILWAY_GIT_COMMIT_SHA (actual deployed SHA).
- KURTEX_SESSION_SECRET: preserve the actual legacy signing secret, verify session compatibility before cutover. Never generate a replacement implicitly.
- KURTEX_TELEGRAM_API_TOKEN, KURTEX_BOT_USERNAME, KURTEX_TELEGRAM_PRIVATE_URL (private kurtex-telegram health origin).
- KURTEX_REDIS_URL, KURTEX_REDIS_NAMESPACE (dedicated production namespace).
- KURTEX_REALTIME_ORIGINS: exact existing Desktop, Live Board, Mobile HTTPS origins.
- DESKTOP_PUBLIC_URL, LIVE_BOARD_PUBLIC_URL, MOBILE_PUBLIC_URL: existing public gateway origins.
- Existing configured KURTEX_S3_* access/endpoint/bucket/addressing settings, KURTEX_S3_ENABLED=1, direct upload and CORS allowlist as verified; Workers AI account/token/model and SERPER_API_KEY via private references.
- No implicit DATABASE_URL or legacy BOT_TOKEN.

### Telegram and worker variables

Telegram: KURTEX_RUNTIME=telegram-postgres; BOT_TOKEN (same bot, only after legacy polling stops); native restricted database URL; final import ID, manifest SHA and KURTEX_TELEGRAM_SESSION_SHA256 from verified import; bot group/identity/developer configuration as required by current bot. Worker: KURTEX_RUNTIME=worker; restricted DB and Redis URLs; dedicated namespace; KURTEX_STORAGE_ENGINE=postgres; final import/manifest; KURTEX_FLEET_KNOWLEDGE_WORKER_ENABLED=1 and KURTEX_PARTS_WORKER_ENABLED=1 only after real provider/job behavior acceptance. With KURTEX_STORAGE_ENGINE=postgres the worker always publishes planned release posts and, when the KURTEX_S3_* settings are present, looks after the attachment bucket (KURTEX_S3_CORS_ORIGINS, removal of abandoned uploads); the parts worker also runs part searches, and catalog checks when PARTS_ENGINE_MAINTENANCE=1, as on the old service. Both use actual backend SHA. Do not start business writers during freeze.

### Start commands

Railway stops reading `railway.json` on 2027-01-01, and services created since cannot use it at all. Every service therefore needs its start command, health check and restart policy in its own Railway settings, not only in the repository. The command in this repository's `railway.json` (`python backup_start.py`) belongs to the old backend alone; the new services must not inherit it.

### Frontend variables and networking

Preserve FRONTEND_SECRET and current public frontend domains. BOT_API_URL targets native API over private Railway HTTP. BOT_PUBLIC_URL must be a browser-reachable HTTPS origin for SSO, not a private hostname. Verify the public auth callback, existing cookie scope, WebSocket routing, exact redirect origins and CSRF before reopening. The current native preview is private; provision or transfer a public authentication/API origin only during approved cutover. Do not move the legacy domain or modify active routing during preparation. Apply maintenance flag to all gateways first; the flag requires redeploy and drain of old instances.

## Historical media and final prerequisites

Retained candidate preflight: 8 supported Telegram references retrieved, 2 unsupported entries, 2 support destination files not verified, no referenced AI blobs detected. Counts refer to the December 10 retained candidate only. Obtain separate original-volume copy matching the selected recovery point, or capture a new coherent database and media snapshot after verified freeze. Do not restore over the active bot volume. Generate the pinned media manifest, run verified_media_transfer without --apply first, then with --apply only against the verified copy and approved destination. Conditional creation prevents overwrites; conflicting/missing originals are blockers. Re-run strict historical_media_audit and verify workspace and remaining volume files. Unsupported Telegram entries must be classified and preserved; never delete or count as verified by omission.

Do not activate until final migration coordinator, restricted roles, exact reconciliation, full provider behavior, all three gateways on the same release, production backup/restore and post-cutover recovery are verified. Keep mobile push disabled until its persistent data is safely migrated or an explicit compatible retention plan is approved. This document does not change Railway settings.


## Updated final-import and push requirements

The frozen bundle import coordinator is documented in final-import-bundle.md. After its reviewed import, import mobile push storage into kurtex_push_<import_id> using the same bundle digest. Native gateway configuration uses KURTEX_PUSH_ENGINE=postgres, KURTEX_PUSH_DATABASE_URL (restricted mobile role), KURTEX_NATIVE_IMPORT_ID, KURTEX_FINAL_MANIFEST_SHA256, KURTEX_PUSH_SNAPSHOT_SHA256 and KURTEX_BACKEND_RELEASE_SHA. Preserve the legacy FRONTEND_SECRET and VAPID keys. The backend activation gate requires the actual push import receipt and rejects runtime roles that can mutate protected acceptance evidence or create objects in public. The mobile role must similarly be restricted: only its own push schema DML and SELECT on acceptance evidence, no DML on import receipts, no ownership or elevated roles. API, Telegram and worker roles need SELECT on the push import receipt but not push subscription contents. Apply permissions with the dedicated migration administrator, never grant access to archived sensitive rows. Update pinned frontend and backend SHAs only after final CI and combined rehearsal. No configuration is applied by this document.

## Control center and backups

kurtex-admin moves on its own, before the business data, because it shows the 503 screens during the cutover. Its database must not be `kurtex_live_*`, and the final import never touches it. At the cutover only its BOT_API_URL changes, to the private address of kurtex-api.

The hourly backup, its restore drill and "Back up now" belong to the SQLite service and end with it. For PostgreSQL, Railway's point-in-time recovery takes their place. It must be on and tried with a real restore into a separate service before `backup_restore_verified` is recorded. The application can't see those backups and says so; it never reports them as good.
