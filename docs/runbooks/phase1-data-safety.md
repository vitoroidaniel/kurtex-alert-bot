# Phase 1 — Data safety gate

Scope: production-hardening only; Kurtex Staging only. This is not PostgreSQL cutover approval.

## Inventory (known from source; reconcile against actual exports)

| Owner | Store | Migration destination |
| --- | --- | --- |
| Backend | kurtex.sqlite3: cases, users, shifts, alerts, preferences, events, notifications, permissions | PostgreSQL domain tables |
| Backend | ai_learning.sqlite3 | PostgreSQL AI learning schema |
| Backend | fleet_knowledge.sqlite3 | PostgreSQL knowledge schema |
| Backend | other SQLite databases, legacy JSON and runtime files under DATA_DIR | Explicit classification and migration mapping |
| Backend | workspace uploads, Telegram media, knowledge/support files | Private object storage and PostgreSQL metadata |
| Dashboard | kurtex-smart-lists.sqlite3 or configured KURTEX_LISTS_DB | Core API / PostgreSQL |
| Dashboard | remaining durable /data files | Inventory and classify |
| Staging | PostgreSQL rehearsal schemas | Preserve separately; not authoritative |
| Staging | Redis queue and cache | Rebuild cache; reconcile outstanding jobs |
| Staging | rehearsal bucket | Inventory and preserve separately |

Do not assume this is exhaustive. Include configured paths outside the mounts, and identify externally hosted Telegram media. Never print operational rows, secrets or file manifests to logs.

## Backup workflow

Railway native volume backups require Pro; do not treat unavailable snapshots as configured.
Application-managed backup is a separate alternative, but the offline export and scheduling steps still need an operator-approved implementation.

1. Use a separately controlled export of each staging data directory. Quiesce all writers for a consistent cross-store recovery point; preserve SQLite WAL files alongside the database when exporting. Do not copy a live database with ordinary file copy. Do not access production.
2. On a private operator machine or isolated recovery environment, using Python 3.12 and the branch dependencies, run for EACH export:

    python -m scripts.phase1_backup inventory /private/export/backend
    python -m scripts.phase1_backup create /private/export/backend /private/bundles/backend-RUN_ID --offline
    python -m scripts.phase1_backup verify /private/bundles/backend-RUN_ID
    python -m scripts.phase1_backup upload /private/bundles/backend-RUN_ID

Repeat for dashboard export. Supply private object-storage configuration through existing KURTEX_OBJECT_* environment variables, never command arguments or Git. Retain the archive key and SHA-256 in a private recovery catalog. The utility uses the configured bucket and a unique backups/phase1 prefix; access, encryption and retention policies must be verified before storing business data. Never commit or expose bundles.

3. On an authorized private runner with version-compatible PostgreSQL client binaries, supply the source DSN as `KURTEX_BACKUP_SOURCE_DSN` and run

       python -m scripts.postgres_backup_verify create /private/bundles/postgres-RUN_ID

   Use an encrypted filesystem and record the manifest checksum independently in the recovery catalog. The archive and per-table fingerprints come from the same read-only snapshot. Transfer the bundle privately to a separate recovery host, verify the trusted manifest, and create an empty localhost database named `kurtex_restore_RUN_ID` (use lowercase letters, numbers, and underscores). Supply its DSN as `KURTEX_BACKUP_RESTORE_DSN` and run

       python -m scripts.postgres_backup_verify restore /private/bundles/postgres-RUN_ID

   The rehearsal verifies table counts and row fingerprints. Reapply service roles and grants using the recovery environment configuration before starting the app. Preserve object inventory, queued work, and external services separately.
4. Download the archives to a new private recovery directory, compare archive SHA-256 to the trusted catalog, inspect members (only regular files, no absolute paths or parent traversal), extract with Python 3.12 tarfile data filter into a new directory, then run phase1_backup verify. Test the actual application against isolated recovered data with Telegram and external integrations disabled. Never overwrite live mounts.
5. Baseline only against a verified offline database. Run scripts.audit_sqlite and scripts.performance_baseline; capture browser and API timings separately.
6. Record evidence: timestamp, source revision, scope, counts, digests, backup identifiers, restore duration, failures and responsible operator. Do not record sensitive rows.

## Release gates (all must have evidence)

- [ ] Complete inventory from both mounts and external stores
- [ ] Verified off-volume backup of every durable store
- [ ] Separate PostgreSQL dump and isolated restore
- [ ] Actual isolated application recovery with file and row reconciliation
- [ ] Scheduled backups and failure alerts configured and tested
- [ ] Recovery objective agreed and measured (proposed RPO 24h, RTO 2h)
- [ ] Baseline for representative 10+ agent usage and historical datasets
- [ ] CI passing on both branches

Do not delete SQLite, change authoritative storage, enable dual writes or promote rehearsal tables before the migration/recovery gates pass. This utility is manual and offline; it is not yet an automated backup service. A checksum proves integrity, not independent backup security or successful application recovery.

## Staging PostgreSQL rehearsal runner

Build `Dockerfile.staging-recovery` and run the container as a dedicated
Railway staging cron service. Supply `KURTEX_BACKUP_SOURCE_DSN` as a Railway
variable reference to the staging Postgres service. The runner accepts only
the staging project/environment IDs and the private Postgres hostname.
The default `rehearse` command takes a consistent dump, restores it into a
temporary loopback-only cluster, compares row fingerprints, and exits. The
temporary cluster and archive are discarded. Console output contains counts
and success or failure status.

The `archive` mode additionally requires `KURTEX_BACKUP_AGE_RECIPIENT` and
the private bucket variable references. Keep the age identity outside
Railway under recovery-operator control. Never put it in service variables
or the repository. Enable archive mode only after testing decryption on
the independent recovery host. Archive mode uploads ciphertext and checks
the complete ciphertext read-back before reporting success.

Download an encrypted object using the recovery host's private bucket
credentials and compare its size and SHA-256 to the success record. Decrypt
using the retained age identity into a restricted temporary directory,
extract the trusted archive, and run `scripts.postgres_backup_verify restore`
against a new loopback `kurtex_restore_*` database. Reapply service roles
and grants and verify application readiness before using a restored copy.

The cron runner covers PostgreSQL. Application volumes, queued Redis work,
and bucket objects need their own recovery evidence.
