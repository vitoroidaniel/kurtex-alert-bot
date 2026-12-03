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


## Phase 2/3 implementation (rehearsal, not cutover)

- SQLite schema v6 adds cursor indexes for history, active reports, notes and attachment categories without rerunning the v5 invoice conversion.
- Install dependencies and create a verified SQLite backup using scripts.backup_sqlite. Use the read-only backup as the source, not the live database.
- Configure KURTEX_REHEARSAL_DATABASE_URL privately. Run python -m scripts.postgres_rehearsal /path/to/verified.sqlite3 --schema kurtex_rehearsal_<unique_run>. The target schema must not exist. Every raw application table is copied in one transaction using COPY, checked by row count and order-independent SHA-256 fingerprints; mismatch rolls back. Unknown types, malformed legacy case structures and invalid identity fail closed. Raw copies preserve values and primary keys, not every runtime constraint/default/sequence/trigger; do not use as production tables.
- Separate typed projections rebuild summaries, notes, files (including Telegram media metadata) and workspace history from all case JSON, with integer USD cents, Central report days, test/simulation classification, foreign keys and indexes. Original raw JSON and normalized SQLite tables are retained separately. Projection checks cover counts and total parsed cents (not a verified payment total). Reconcile child content and duplicate legacy IDs before cutover.
- File bytes, other SQLite databases, external storage and non-SQLite JSON remain outside this rehearsal; inventory, migrate and verify them separately. Existing SQLite data is authoritative. No automatic startup migration, dual-write, or active PostgreSQL query routing is enabled. Implement transactional PostgreSQL repositories and differential tests before enabling any live reads/writes.


## Phases 4/5 incremental deployment
- Done pages use optional keyset page_cursor with (opened_at,id), existing offset clients still work. Exact all-history lite search runs in bounded SQL pages; literal matching still scans candidate JSON, not a full-text index. Smart search and complex filters retain legacy behavior. Frontend currently hydrates all Done pages to preserve local operators, selection, and exports; true demand paging requires coordinated UI changes.
- Redis is an optional 600ms shared cache of case/presence version numbers for WebSocket/SSE polling, never the source of truth. HTTP board versions and durable events remain in SQLite. Redis failures fall back to SQLite with a short cooldown. No presence payloads, customer information or session secrets are cached. Backlog batches are drained even when the version stops changing. Redis is not yet a pub/sub event bus or distributed presence store.


## Phase 6: object storage preparation
- Existing uploads now validate and copy in bounded chunks to a temporary local file, publishing atomically before metadata commit. Existing download, delete and version APIs remain unchanged.
- Private S3 rehearsal bucket is configured via KURTEX_OBJECT_* environment references. scripts.mirror_workspace_files copies an offline workspace_uploads backup into content-addressed rehearsal keys, downloads each object to verify SHA-256 and length, and writes an exclusive private manifest. Keep original files and all versions. Partial runs are not a completed migration. Telegram media, knowledge/support files and other stores need separate inventory. No live object reads/writes, signed URLs, or file deletion are enabled. Reconcile manifests with case metadata and test authorization, range requests, rollback and deletion semantics before cutover.


## Phase 7: background processing and analytics preparation
- Repair Spend streams the authoritative SQLite read transaction, retaining only report aggregates, and caches up to 24 reports for 30 seconds per process, keyed by case version, Central date and every filter. Existing authorization, calculation and fallback remain unchanged. First requests still scan all cases; PostgreSQL SQL aggregation is not live.
- scripts.postgres_financial_reconciliation provides read-only SQL daily sums over a rehearsal projection (not equivalent to full business-rule-filtered Repair Spend). Do not expose these totals to managers as actual payment data.
- scripts.v2_worker is an explicitly staging-only RQ worker entry point, using a dedicated private Redis queue; initial supported job is checksum verification of an immutable rehearsal object. No API enqueues jobs yet. Run it as a separate service only after configuring the start command and bucket/Redis references; never start a second Telegram bot. AI/OCR/PDF jobs and live analytics offloading remain follow-up work.


## Dashboard and Live Board completion work
Ordinary lite history filters now stream through the paged SQLite path, including date, status, agent, source and test filters. The legacy smart-search ranking and home-attention order remain unchanged. The SQL predicate still examines JSON, and a count still scans matching records; full-text indexing and PostgreSQL cutover are separate work. Statistics cache publication requires an unchanged case version across calculation.


### Phase 08C: bounded API contracts
Optional history sort supports newest, oldest, unit, driver and status. Non-default sorts use offset pages; newest retains keyset cursor. `/api/case?id=...&section=notes|attachments|history|telegram_media` returns at most 100 items, total and revision; consumers pass revision on later requests to reject stale pagination. History is manager/developer restricted. This slices one existing case JSON record; it is not yet a normalized PostgreSQL query. Existing clients retain their full-detail contract.

### Indexed search rehearsal
`python -m scripts.build_fts_rehearsal /path/to/verified-copy.sqlite3` creates a transactional FTS5 index and update triggers on an offline copy. The optional `search_mode=indexed&lite=1` endpoint uses word-token AND semantics and existing authorization and filters; it rejects missing indexes. Literal substring and smart search remain unchanged. No index is installed on live SQLite yet. Benchmark index build time and mutation overhead, and verify supported SQLite builds before enabling.

### Phase 09/10 gates
Use `scripts.v2_restore_verify` on a verified offline backup to restore to a new file, check SQLite integrity and foreign keys, and reconcile every table's row counts and order-independent fingerprints. Never overwrite the live file. Production cutover requires separate verified PostgreSQL and object-store recovery, authorization/concurrency/browser tests, write fencing, final reconciliation and a tested rollback. No production data migration or automatic restore is enabled by this change.

### Isolated 50-agent capacity check

Run the PostgreSQL API integration test with `KURTEX_TEST_CAPACITY_CASES` set to
`10000`, `50000`, or `100000`. The test requires an empty dedicated loopback
PostgreSQL database named `kurtex_test`. It refuses existing Kurtex schemas.
The optional archive rows are synthetic and do not go to Railway staging.

```sh
KURTEX_TEST_CAPACITY_CASES=100000 \
python -m unittest discover -s tests -p 'test_phase3_postgres_api.py' -v
```

The test starts 50 authenticated detail reads together, then starts 50 rank
changes together. It checks the final ranks and event counts. At the optional
scales it also measures a single literal history search with an exact total.
The timings include the Flask request but exclude network and browser rendering.

PostgreSQL 16.2, isolated results on the code in `42cfc91`:

| Cases | Case read p95 | Rank write p95 | Single history search |
| ---: | ---: | ---: | ---: |
| 10,000 | 206 ms | 261 ms | 104 ms |
| 50,000 | 264 ms | 237 ms | 505 ms |
| 100,000 | 258 ms | 295 ms | 959 ms |

All requests in these runs succeeded, with no missing or duplicate rank events.
The typical read target of 150 ms remains unmet in the burst test. The 100,000-case
history result requires further optimization and repeated p95 measurement.
