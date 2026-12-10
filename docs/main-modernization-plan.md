# Mainline modernization and storage migration

Production remains on SQLite. The current production `master` (backend) and `main` (desktop/mobile) are the only development baseline. The former hardening branches and their staging project are preserved but are not used for this implementation. Never import their databases, configuration, secrets or code into production.

## Refactoring sequence

1. Preserve the production refs: `backup/mainline-infrastructure-2026-12-10` in backend, desktop and mobile. Preserve native Railway snapshots as well as the existing verified hourly backup engine.
2. Extract self-contained routes and helpers from the current production source, injecting dependencies; preserve URL, endpoint name, role check, CSRF behavior and response contract. The developer operations extraction is the first step.
3. Port auth, notifications, preferences, fleet and cases separately. Split workspace board by mutations, attachments, history and realtime. Maintain compatibility imports for existing workers and test all affected consumers.
4. Consolidate frontend source and generated bundles only after mapping the build inputs; don't remove a deployed asset or duplicate-looking file until its references and build path are verified.
5. Gate each merge on tests, vulnerability audit, pre-start verified backup, migration rehearsal and readiness. Compare case IDs, individual financial fields, notes, attachment references and audit records.

## Storage migration

Use a separate non-production Railway environment and independent credentials. Provision PostgreSQL and a Redis-compatible service only there first. Disable production Telegram polling, notification delivery, external writes and production attachment credentials. Use a synthetic or sanitized database for tests.

PostgreSQL is the eventual durable source of truth: relational constraints, transactions, indexes, bounded pool, statement timeout, lock timeout and versioned schema migrations. Redis is disposable infrastructure for cache, presence, distributed rate limits and queues where useful; never the authoritative store for cases, expenses, attachments or audit history. Keep attachment bytes in object storage.

Reconcile **every current production domain** against a newly designed mainline importer and target schema, including the newer financial audit, recycle bin, account/session state, security events and smart lists. Do not import stale authentication state into an independent environment. Review timestamp and monetary precision (integer cents or exact numeric) and JSON compatibility. Verify all existing permissions and API contracts.

Rehearse on an isolated consistent snapshot, measure import time, verify individual record hashes and monetary totals, verify notes/attachments and compare API output. Run concurrent agent write/read tests, conflict and restart tests, PostgreSQL backup/restore, Redis outage tests, and an application recovery drill. No automatic fallback to a stale SQLite database after PostgreSQL accepts writes.

For actual cutover: schedule a write freeze, take a verified final snapshot, reconcile the final import, keep the old SQLite data read-only, enable the new runtime only after acceptance tests pass, and monitor. Abort before writes if validation fails; after writes, rollback requires a tested reverse synchronization or recovery plan. Do not silently switch engines.

The independent encrypted offsite backup destination still requires provider credentials and verified retention. PostgreSQL backups need their own tested, independent restore procedure; SQLite snapshot code is not a PostgreSQL backup implementation.

## Inventory gate

Download and verify a recovery point into an isolated directory; include its manifest. Run `python -m backend.storage.migration_inventory /path/to/snapshot --manifest /path/to/snapshot/manifest.json --output /path/to/new-inventory.json`. The command refuses active databases with WAL/journal files, missing or mismatched snapshots, corrupt SQLite files and an existing output file. It reports schema metadata, counts, indexes, constraints, triggers, foreign-key violations and file checksums without exporting row contents. Treat the inventory as private operational metadata. Do not reuse authentication/session values in staging. A successful inventory is not proof of PostgreSQL compatibility: each table requires an explicit mapping and verified import before cutover.

## Independent runtime boundaries

Retain the existing combined service until the API, Telegram polling, and asynchronous work can share a tested durable database without relying on a common local volume. Use separate process entrypoints, service credentials, health checks, durable job identifiers, bounded retries and idempotent writes. Prevent two pollers using the production token. A separate Live Board frontend uses the same versioned API; it never receives database credentials. Redis is optional acceleration and coordination, not a source of financial data. During Redis downtime, use explicit degraded modes. Avoid adding permanent Railway services until their startup and shutdown contracts pass isolated tests.
