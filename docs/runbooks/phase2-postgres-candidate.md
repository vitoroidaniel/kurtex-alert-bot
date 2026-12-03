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
