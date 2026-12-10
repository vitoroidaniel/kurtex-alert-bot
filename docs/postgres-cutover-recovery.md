# PostgreSQL release and recovery policy

## Current deployment boundary (2026-12-10)

- The existing combined bot/API remains the authoritative SQLite writer.
- The independent API service runs in private standby: its infrastructure probe succeeds, its application readiness returns 503, and it serves no live business traffic.
- The independent worker owns only the versioned PostgreSQL queue `kurtex_runtime_jobs_v1`. It processes the registered `cache:invalidate` kind, with no application producers connected yet. No business jobs or synthetic records were seeded.
- The recovery service continues verifying legacy database snapshots. Native PostgreSQL rehearsals reconciled real source records, and the workspace bucket originals were independently verified.

## Before activating native storage

Require a reviewed complete repository/route/worker inventory, shared authorization, exact native import reconciliation, original media coverage, a consistent write-frozen snapshot and a restoration rehearsal. Reject unknown schema versions and missing dependencies. Never allow a service to choose SQLite because PostgreSQL is unreachable. Use scoped runtime credentials; the current private infrastructure bootstrap references database-owner credentials and must be narrowed before application activation. The dedicated runtime branch's Railway start command is not a replacement for the bot deployment configuration.

## Write freeze and rollback

Before the first native production write, freeze every producer: website mutations, Telegram callbacks, scheduler jobs, imports, AI/background operations and attachment finalization. Drain in-flight requests and record the source backup ID, verified manifest checksum, migration ID, schema version and PostgreSQL WAL position. Validate the final native import and recovery point before routing traffic. Preserve the original volume and the signing keys, with access restricted to recovery operators.

After the first PostgreSQL write, **PostgreSQL stays authoritative even if a release is rolled back**. Roll back code only to a compatible native-storage release. If none exists, return to maintenance mode and repair forward; never restart a SQLite writer from the pre-cutover snapshot. Re-enabling SQLite would require a separate, complete reverse migration and reconciliation that has not been implemented.

For database failure, freeze all writes and restore PostgreSQL PITR to a new service, not over the active database. Retain the original database/volume. Verify the restored transaction boundary, case IDs, exact financial cents, comments, positions, permissions, authentication and attachment references, including writes after the initial cutover. Compare the recovery position to the last acknowledged write; reconcile missing writes from durable audit/outbox records before reopening. A point-in-time restore alone does not prove zero RPO. Do not claim lossless rollback until recovery of post-cutover writes has been demonstrated.

## Backup coverage

Railway reports PostgreSQL PITR enabled and daily/weekly/monthly volume schedules; bot and mobile volume schedules are also enabled. The object-store database backup and the real-data restore rehearsal cover SQLite database files. The 565 verified workspace originals exclude Telegram media, support files, other local media and signing/configuration files. These remaining non-database files require an isolated copy of the mounted volume and checksum inventory; do not replace the active volume just to inspect a backup.

## Release gate

The integration PR remains draft until all native write paths, application wiring, non-database files, job producers, final restoration, secret isolation and CI are verified. Do not merge the deployment-only branches into the default bot startup configuration.
