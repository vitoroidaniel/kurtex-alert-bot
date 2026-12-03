# Phase 2 — PostgreSQL runtime migration candidate

Scope: both production-hardening branches, Kurtex Staging only. SQLite remains authoritative. Phase 1 recovery and CI are not yet certified.

## Implemented first slice

- backend/storage/postgres_cases.py: isolated candidate schema v1; a bounded psycopg pool, transaction/lock timeouts, schema ledger, primary keys, foreign keys, request uniqueness and case paging indexes.
- Case payload is preserved in JSONB for legacy compatibility. Separate child rows retain every note, attachment, Telegram media reference and history item with its original ordinal. These are a transitional projection; the final normalized child write APIs are not implemented.
- Atomic initial claim uses row-level locking, expected revision, an actor-scoped idempotency receipt and an outbox event in the same transaction. Callers still need existing authorization, reassignment and other domain rules. Operation inputs (including timestamp) must be stable for a retry. Outbox delivery/replay is not enabled; identity allocation alone is not a commit-order event cursor.
- Bounded summary paging returns 1–100 cases, using the legacy raw timestamp ordering. Typed timestamp migration, monetary columns, search indexes and canonical sort semantics need further reconciliation.
- scripts/phase2_import_cases.py reads a verified offline Phase 1 bundle, creates a fresh candidate schema, imports and compares every case and child, then commits once. Any mismatch or duplicate request rolls back the complete schema. This is not a full migration of normalized SQLite tables, historical event cursors, users, sessions, AI or files.

## Rehearse only

Use an isolated PostgreSQL database and a verified offline bundle; never point the importer at the authoritative application database. Set KURTEX_REHEARSAL_DATABASE_URL through private environment configuration, not shell arguments or Git. The schema must be new.

    python -m scripts.phase2_import_cases /private/bundles/backend-RUN_ID --database kurtex.sqlite3 --schema kurtex_candidate_run_id

The existing scripts.postgres_rehearsal remains the raw-table preservation/reconciliation tool. It does not supply runtime constraints. Compare both results and explicitly reconcile legacy normalized tables against case payloads before accepting migration.

Run candidate integration tests with KURTEX_TEST_POSTGRES_URL pointing only at a dedicated test database. Tests create and remove unique test schemas. Never set that variable to a live application database.

    python -m unittest discover -s tests -p 'test_phase2_postgres_cases.py' -v

## Remaining before cutover

1. Finish Phase 1: verified off-volume backup, isolated restore, repeatable scheduling and alerting; green CI and measured baselines.
2. Inventory and migrate all permanent stores, including dashboard Smart Lists, users/permissions, sessions, notifications, shifts, preferences, AI/knowledge and case event history; preserve all legacy IDs, metadata and financial totals. Resolve duplicates and divergent sources explicitly. No silent fallback or dual writes.
3. Build real domain repositories for all case mutations, including assignment/reassignment, notes, deletes, board ordering and attachments. Differential tests against SQLite and authorization tests are mandatory.
4. Use versioned schema migrations and least-privilege runtime roles; migration credentials separate. Add typed timestamps, monetary values and indexed search. Design reliable outbox delivery and ordered replay.
5. Run full staging import with row/child/file reconciliation, concurrency and browser tests, recovery and rollback drills. Keep Telegram side effects disabled in isolated recovery.
6. Fence writers; reconcile final delta; explicitly enable PostgreSQL for all participating services together. No automatic schema switch on startup. Never delete SQLite during this phase; retain read-only rollback snapshot and define treatment of post-cutover writes.

No live database routing or Railway variable change is introduced by this slice.


## Unified multi-store migration (schema ledger v2)

The new scripts.phase2_import_all command accepts two verified Phase 1 bundles and creates one new PostgreSQL candidate schema in one transaction. It imports case payloads and children, typed users/roles/shifts/notifications/preferences, login codes, remember grants, message-cleanup records and Smart Lists (including archived lists, entries, appearances and audit history). It preserves all SQLite tables and row values, including unknown stores, blobs, SQLite sequence rows and original schema definitions, in a restricted legacy archive. It checks every raw archived row by ordered SHA-256 and verifies typed domains separately. This is not a substitute for the original backup: hidden virtual-table columns, physical DB pages and non-database files are not reconstructed from the archive. Files and legacy JSON are catalogued by hash, but their bytes remain in the original bundle. AI, knowledge, support, alert state and event cursors are archived only until runtime mappings exist.

    python -m scripts.phase2_import_all /private/bundles/backend-RUN /private/bundles/dashboard-RUN --schema kurtex_candidate_run_id

Use explicit --main-db, --smart-db and --backend-smart-db relative member paths when configured locations differ. Both Smart Lists stores are inspected; when both are present their mapped values must match exactly. Differences stop the migration. Reconcile ownership, list IDs and audit entries outside the live databases, then re-export verified bundles. Never discard one source just to pass this gate.

The candidate DomainRepository implements bounded Smart Lists entry reads, user lookup, single-use account codes and remember grants (issue, consume, expiry, revocation and message cleanup). Authentication and permissions still run on SQLite; no application entry point enables these candidate methods. The archive contains private operational data and credential digests: isolate permissions and never grant ordinary API roles access to archive tables. Verify actual backup and restore, runtime write parity, role/access restrictions, smart-list ownership and audit sequences before any switch. CI has dedicated migration tests but execution evidence is required.

Remaining Phase 2 gates: actual verified exports and imports, reconcile every raw and normalized representation, typed/runtime repositories for all remaining stores and mutations, full integration and load tests, one coordinated write fence and cutover with rollback/recovery. No live migration was performed by adding these tools.
