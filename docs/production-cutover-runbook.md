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


## Final operator execution checklist (supersedes older implementation-status notes)

Do not execute a production restore on the mounted legacy bot volume to obtain a media copy. Restore a separate volume in a dedicated isolated environment; verify the volume backup identity and its association with the database snapshot. The current daily volume backup is not automatically the same recovery point as the retained database candidate.

1. Pin backend, desktop and mobile commits and obtain green full gateway, provider, and populated Sheets restore results. Include the mobile push database and all non-database files in the source inventory. Do not infer provider access from environment-variable names.
2. In a private one-shot probe service, run provider_release_probe with service references, no BOT_TOKEN or database writer configuration, no public domain, no restart loop. A successful result verifies basic connectivity only; verify actual historical media, signed upload/read and provider-dependent API behavior separately. Do not set release evidence from this probe alone.
3. On the isolated read-only restored volume, run media_copy_manifest; independently retain the exact manifest digest. Run historical_media_audit on the matching read-only PostgreSQL candidate. Record exact counts, unmatched references and workspace original verification. Never erase unresolved media.
4. Obtain agreement on a maintenance window. Notify agents; block Desktop, Live Board and Mobile mutations, stop legacy Telegram polling/webhooks, periodic jobs, backup writers that mutate state, and mobile push writers. Stop or isolate every writer before taking the final snapshots. Confirm via process status, database transactions and two successive stable durable-data inventories; avoid starting two pollers. If freeze cannot be demonstrated, abort.
5. Capture the final standalone SQLite snapshots plus volume/object manifests, including Telegram conversation state and financial cents. Verify independent backup recovery and reconcile against the frozen source, not an older candidate. Keep the legacy volume and services recoverable and writes blocked.
6. Create a new final PostgreSQL database with restricted application roles, native schemas, sequences and exact reconciliation. Separate migration administrator and runtime credentials; prevent runtime roles from changing release evidence. Only a verified operator may record acceptance evidence. API, Telegram and enabled business workers must all require the same final import ID, manifest SHA and exact backend release SHA through verify_release; never manually manufacture true flags.
7. Start the native services with traffic blocked. Verify readiness, real provider behavior, single poller coordination, all client contracts and recovery. Keep the legacy writers stopped. Enable traffic only after the final approval; verify known cases, financial totals and attachment retrieval. Log the first accepted PostgreSQL write.
8. Before the first accepted write, rollback may re-enable the verified frozen source if no new writes occurred. After that point, preserve and restore PostgreSQL data; do not point clients back at old SQLite. A tested production recovery procedure and independent backup are mandatory.
9. Keep SQLite/JSON archival data and backups until the retention policy and recovery acceptance are satisfied. Remove legacy runtime only after the new release is accepted. TypeScript modernization is a separate follow-up.

The native API, standalone Telegram process, and enabled native business workers use the same release evidence gate. This checklist is preparation, not permission to execute a freeze or activate production.


## Maintenance control implementation

Use `KURTEX_MAINTENANCE_MODE=on` on all three gateway deployments to render HTTP 503, including old browser API requests, and suppress the mobile push worker. No remote unauthenticated controller or timed auto-unfreeze is implemented. The flag is read at process startup: every old replica must be drained and terminated, and the operator must verify the new deployment ID and status endpoint on each gateway. Keep them closed until the final release gate passes.

Deploy the legacy backend with the same flag and the existing `backup_start.py` entrypoint only after announcing the freeze and stopping old writers. This entrypoint acquires the legacy volume polling lock and starts a status-only HTTP process, without importing the bot, API or periodic backup/migration startup. The log receipt proves this process did not start those writers, not that every other writer has stopped. Confirm the old deployment terminated, mobile push thread stopped, all other writers disabled, no outstanding uploads or writes, and stable durable inventories. The native API gate blocks all non-health requests when frozen; standalone Telegram and worker entrypoints refuse startup in freeze mode. No automatic rollback or automatic reactivation.

The status endpoint is `/health/maintenance` (GET/HEAD), separate from readiness. Keep gateways in maintenance while the final private native API is verified; enable workers/Telegram only at the approved write-activation point. Do not count a status screen as evidence of a complete write freeze. Existing browser tabs detect the gateway flag on the next status poll; in-flight requests started before activation require explicit drain verification. Announce via Telegram before stopping polling; send a completion notice only after production smoke tests pass.
