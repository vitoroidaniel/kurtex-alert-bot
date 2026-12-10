# Production stabilization and controlled cutover

Status: NOT authorized by this document. The existing SQLite runtime remains authoritative. Do not point production to rehearsal schemas.

## Required evidence before cutover

| Gate | Evidence |
| --- | --- |
| Source baseline | Exact commit IDs, green CI on final combined branches, dependency audit and known unresolved issues |
| Storage coverage | Verified recovery snapshot inventory of all databases and non-database files; explicit mapping of every durable table/domain |
| Financial parity | Case-level and aggregate integer-cent reconciliation, legacy amount preservation, attachments, notes and financial audit |
| Application parity | Production repository read/write support, versioned migrations, permissions, idempotency, integration tests for all clients |
| Infrastructure | Independent API/Telegram/worker readiness, single-poller coordination, bounded pools, Redis degraded mode |
| Recovery | Independent encrypted offsite backup, tested PostgreSQL backup/restore with measured RPO and RTO, documented recovery owner |
| Workload | 50k-case and 30-client synthetic baseline, realistic end-to-end workload and 72-hour soak with memory/queue/latency telemetry |
| Rollback | Tested rollback before writes; tested reverse sync or forward recovery after PostgreSQL writes |
| Approval | Named operations owner and agreed maintenance window with agents notified |

The synthetic benchmark tests only bounded case reads on an isolated PostgreSQL schema. It is not a production latency or uptime claim. Preserve benchmark environment, run ID, sample count and percentile output for comparisons. Set measured service budgets only after real workload and resources are known.

## Sequence

1. Reconcile all repositories and final combined deployment commits; verify release CI.
2. Take and independently restore a verified backup. Inventory every persistent file and record counts/checksums without publishing business data.
3. Rehearse migration in isolation with production integrations disabled. Verify API/permissions, notes, files, exact money and historical records. Abort on any mismatch.
4. Schedule a write freeze. Stop all writers, including Telegram and background jobs, without starting a second poller. Verify no active writes. Take a final verified snapshot.
5. Import into the production target only with versioned migrations and restricted credentials. Reconcile exact records and run pre-traffic checks. Keep source volume read-only.
6. Enable traffic after gates pass. Monitor request errors, p95 latency, financial totals, database pool, job backlog, bot heartbeat and attachment integrity. Abort before writes if any invariant fails.
7. After writes are accepted, never automatically fall back to stale SQLite. Use the tested recovery procedure; preserve all post-cutover writes.
8. Retire obsolete services/files only after acceptance and rollback retention period. Keep independent backups and documented ownership.

## Ongoing operation

Monitor health, storage capacity, dependency vulnerabilities, certificate/credential expiry and backup freshness. Test recovery periodically, record incidents and patch security issues even during a feature freeze. No claim of unattended six-to-twelve-month operation is warranted without these operational controls.

The sheets rehearsal maps Smart Lists and Fleet Sheets with explicit schema coverage, streaming attachment byte checks and Smart Lists row ordering. Live presence expires rather than importing active sessions. These shadow tables do not yet implement the production grid write repository, access enforcement, sequences, constraints or object-storage conversion. A final migration coordinator must run every required domain; the core loader now recognizes separately mapped sheet tables rather than rejecting them as unknown.

AI domain shadow migration verifies chat, learning, fleet knowledge and knowledge-index database rows, including reviewed status and deleted-case tombstones. Every referenced content-addressed AI media object must exist in the supplied isolated media copy and match its SHA-256. This is not an object-storage migration: the final backup inventory must explicitly capture AI media bytes, and the destination objects and application access must be verified before cutover.
