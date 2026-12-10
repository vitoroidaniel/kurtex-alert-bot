# Mainline modernization and storage migration

Production remains on SQLite. The `production-hardening` branch is a reference, not a merge target: it contains a modular Flask application, domain routes, a PostgreSQL connection pool and a PostgreSQL rehearsal workflow, but it has diverged substantially from the production branch. Never replace production with that branch wholesale.

## Refactoring sequence

1. Preserve the production refs: `backup/pre-refactor-2026-12-10` in backend and desktop.
2. Extract self-contained routes and helpers from the current production source, injecting dependencies; preserve URL, endpoint name, role check, CSRF behavior and response contract. The developer operations extraction is the first step.
3. Port auth, notifications, preferences, fleet and cases separately. Split workspace board by mutations, attachments, history and realtime. Maintain compatibility imports for existing workers and test all affected consumers.
4. Consolidate frontend source and generated bundles only after mapping the build inputs; don't remove a deployed asset or duplicate-looking file until its references and build path are verified.
5. Gate each merge on tests, vulnerability audit, pre-start verified backup, migration rehearsal and readiness. Compare case IDs, individual financial fields, notes, attachment references and audit records.

## Storage migration

Use a separate non-production Railway environment and independent credentials. Provision PostgreSQL and a Redis-compatible service only there first. Disable production Telegram polling, notification delivery, external writes and production attachment credentials. Use a synthetic or sanitized database for tests.

PostgreSQL is the eventual durable source of truth: relational constraints, transactions, indexes, bounded pool, statement timeout, lock timeout and versioned schema migrations. Redis is disposable infrastructure for cache, presence, distributed rate limits and queues where useful; never the authoritative store for cases, expenses, attachments or audit history. Keep attachment bytes in object storage.

Reconcile **every current production domain** against the hardening branch importer and schema, including the newer financial audit, recycle bin, account/session state, security events and smart lists. Do not import stale authentication state into an independent environment. Review timestamp and monetary precision (integer cents or exact numeric) and JSON compatibility. Verify all existing permissions and API contracts.

Rehearse on an isolated consistent snapshot, measure import time, verify individual record hashes and monetary totals, verify notes/attachments and compare API output. Run concurrent agent write/read tests, conflict and restart tests, PostgreSQL backup/restore, Redis outage tests, and an application recovery drill. No automatic fallback to a stale SQLite database after PostgreSQL accepts writes.

For actual cutover: schedule a write freeze, take a verified final snapshot, reconcile the final import, keep the old SQLite data read-only, enable the new runtime only after acceptance tests pass, and monitor. Abort before writes if validation fails; after writes, rollback requires a tested reverse synchronization or recovery plan. Do not silently switch engines.

The independent encrypted offsite backup destination still requires provider credentials and verified retention. PostgreSQL backups need their own tested, independent restore procedure; SQLite snapshot code is not a PostgreSQL backup implementation.
