# Kurtex V2 — Architecture & Performance Modernization

Branch: production-hardening. This is an incremental migration, not a cutover.

## Phase 1 — baseline and hot paths
- Request timings on API responses; slow/error logs use route templates only.
- Board delta reads fetch changed cases in a single bounded batch.
- Run scripts.performance_baseline against a verified SQLite backup, never against a busy production database for benchmarking.
- Capture cold/warm API p50/p95, browser render durations, payload sizes, write contention, and reconnect behavior. Current latency targets are goals, not measurements.

## Phase 2 — PostgreSQL preparation
- Inventory every SQLite database and JSON/volume-backed store (including AI and knowledge stores).
- Establish typed repository contracts per domain. Keep SQLite authoritative until migration validation succeeds.
- Use PostgreSQL with explicit migrations, pooled connections, parameterized queries, transactions and matching role checks.
- Map case IDs, revision semantics, timezone/date handling, decimal USD amounts, note/attachment IDs and durable event cursors. Preserve historical and test data with explicit classification.
- Rehearse on a backup in an isolated database. Verify row counts, per-table checksums, duplicate IDs, foreign keys, file checksums and financial totals. Test Telegram, dashboard, notifications and concurrent edits.
- Cutover requires a write fence, final reconciliation, tested restore and rollback plan. No dual-write without consistency guarantees.

## Later phases
Bounded case summaries, cursor pagination per lane and history, server search, distributed presence and durable event replay, object storage, SQL analytics, background workers, then optional Angular/TypeScript migration preserving the existing design.

## Acceptance targets
Typical API read p95 <150 ms; case mutation p95 <300 ms; propagation p95 <500 ms; board load <1.5 s; search p95 <300 ms. Measure against 100k cases, 1M notes, 300k attachment records, 2M events, 50 concurrent agents in a separate test environment. No simulated users or edits in ordinary staging. Zero lost or duplicate acknowledged mutations.
