# Mainline storage and release-readiness contract

## Data ownership

The application still runs on SQLite. PostgreSQL and Redis exist in production and isolated validation, but are not active application storage. No new deployment should silently select a different data source.

Mutable business data (cases, expenses, users, permissions, shifts, lists, notifications, AI knowledge, preferences, settings) belongs in transactional repositories. JSON is still a valid encoding inside database columns and for API payloads. Keep schemas, migration files, build manifests, static reference seeds and deployment configuration in version control. Keep credentials in Railway secret variables, not SQL tables or tracked files. Redis is disposable acceleration, never authoritative business storage.

The current mainline server references these file-based domains:

| File | Classification and migration action |
| --- | --- |
| cases.json | Legacy case snapshot/fallback; keep until every reader is mapped and stale fallback is explicitly retired. |
| kurtex_intelligence_state.json | Imported on first use into kv_state document:intelligence-state; subsequent writes transactional; original retained. |
| knowledge_notes.json | Imported on first use into kv_state document:knowledge-notes; subsequent writes transactional; original retained. |
| ai_maintenance_knowledge.json | Mutable canonical AI knowledge; needs transactional repository and index synchronization. |
| issue_summaries.json | Derived AI cache; classify before moving to Redis with TTL. |
| ai_chats.json | Legacy reference; verify current chat-store migration and consumers before deleting. |
| parts_manual_ai.json | Versioned reference seed; separate editable business catalog from defaults. |
| settings.json | Nonsecret deployment configuration fallback; classify deployment settings vs editable business settings. |
| bot_runtime.json | Ephemeral heartbeat; replace with expiring runtime state when distributed services are active. |
| telegram_report_sessions.pickle | Persisted in-progress Telegram conversations; replace with versioned typed durable state. Never load untrusted pickle. |

This list is not a complete production-volume inventory. Inventory all SQLite databases and non-database files from a verified recovery copy before declaring migration complete. Preserve legacy files and verify exact row counts, checksums and financial reconciliation. Never delete a file solely because a source search has no matches.

The first-read imports are not a destructive schema migration. They reject malformed legacy documents rather than replacing them with empty values. Keep the original files as evidence. **Once new edits land in kv_state, rolling back to older code that reads only those files would expose stale state.** Roll forward or export and reconcile current database documents in a controlled write freeze before using an old release.

## Long-lived production release gates

- Application parity: complete all PostgreSQL repositories, migrations, constraints, indexes, session and role checks, exact row reconciliation, non-case storage domains, and attachment reference integrity. Do not connect a live service to incomplete shadow tables.
- Service independence: separate API, Telegram and worker processes only after shared durable storage and one-poller coordination exist. Durable jobs must have idempotent handlers, retry and lease fencing. No production worker may share another service's SQLite volume.
- Recovery: native backup and PITR verification, independent encrypted offsite backup including originals and application state, PostgreSQL restore rehearsal and measured RPO/RTO. Keep the old volume until rollback/recovery is tested and the new system is accepted.
- Security: dependency scan, permission matrix, session and file authorization, abuse/rate tests, secret inventory, external penetration test and remediation. Passing automated tests is not certification.
- Performance: realistic concurrent agents and long-running workload with cases, search, attachments, reports and reconnects; monitor memory, latency, queue backlog, database connections and errors. Set resource limits from measurements.
- UI: component adoption across desktop/mobile/Live Board, generated-asset consistency, browser regression, accessibility and small-screen checks. Keep old CSS until visual parity; extract Live Board state, transport, rendering and actions incrementally.
- Operational maintenance: alerts with an accountable owner, rollback and incident runbooks, periodic restore drills, storage/cost limits, certificate and credential rotation, supported dependency versions. Avoid feature updates during a stabilization window, but continue security patches and health checks.

Do not claim the application can be unattended for 6–12 months. It should tolerate ordinary restarts, transient provider outages and worker failures without data loss; somebody still needs to respond to alerts and security updates.
