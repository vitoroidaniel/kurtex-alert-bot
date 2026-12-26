# Document and worker validation

Phase 3 adds version-checked PostgreSQL document reads and writes for the existing core rehearsal schema. It does not route production requests to PostgreSQL. Existing imported values and versions remain intact; concurrent stale writers receive explicit conflicts.

Phase 4 adds an isolated transactional worker contract. A bounded claim and fencing token protect job completion; database effects and completion are committed together or rolled back together. Handlers must not call Telegram, AI providers or object storage inside this transaction. Those operations need durable outbox/idempotency and timeout designs.

CI exercises real PostgreSQL with synthetic state and 12 concurrent document writes. Validation uses the existing environment guard. No production schema, SQLite data, Railway service or credential is touched.

Before runtime activation: finish all case/domain repositories and production migrations; integrate authorization; verify actual backup inventory, exact reconciliation, independent backups and rollback; establish service credentials and production-ready handler contracts.
