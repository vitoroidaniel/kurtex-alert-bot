# Final import bundle — operator preparation

The coordinator requires an independently reviewed, write-frozen bundle mounted read-only. It does not create a freeze merely because a flag is set. Preserve every legacy data and media file, original bot/mobile volumes, and independently recoverable backups.

Root contains the standalone backend SQLite databases plus database-manifest.json in existing recovery format, ai-media originals, telegram_report_sessions.pickle, mobile/kurtex_push.sqlite3, media-manifest.json, volume-inventory.json, freeze-receipt.json, and cutover-bundle.json.

cutover-bundle.json format 1 contains import_id (32 hex), release_sha (40 hex), and members mapping each of database-manifest.json, telegram_report_sessions.pickle, mobile/kurtex_push.sqlite3, media-manifest.json, volume-inventory.json, freeze-receipt.json to its exact SHA-256. The separate freeze receipt binds import_id, database_manifest_sha256, volume_inventory_sha256, writer_shutdown_confirmed, stable_inventory_confirmed, old_deployments_drained, and operator_review_reference. Those are operator attestations requiring actual shutdown/inventory evidence, not automated proof. The outer bundle checksum is the final manifest identity.

Use the explicit final-import role with maintenance on, private migration administrator URL and no application database or polling credentials. Run the coordinator with the bundle path and exact bundle SHA. It creates only a new kurtex_live_<import_id> database, copies archive and six native domains, reconciles rows and financial cents, validates repository reads, imports Telegram drafts, and retains the new database read-only by default. A failed newly created target is removed; an existing database is never reused or deleted. It does not activate services or grant runtime roles.

Mobile push import requires a separate reviewed step: the verified snapshot checksum from the bundle and the same outer manifest digest. An administrator must explicitly enable writes for the import step, import using the mobile push migration tool, revoke admin privileges from runtime roles and restore the traffic block. All media, runtime provider behavior, actual combined client rehearsal, recovery, and exact final release contracts remain independent acceptance gates. The coordinator deliberately emits application_ready=false and external_attachments_verified=false. No automatic change of these flags. Final cutover remains operator-controlled.

## The commands, in order

Everything runs in the container of the old backend while it is in maintenance mode, because its volume can be attached to only one service. Take a new folder outside the volume for the bundle, for example `/tmp/kurtex-bundle`. It is lost when the container restarts; build it again in that case.

1. Build. The tool reads the volume twice, at least ten seconds apart, and again after copying. It stops if anything changed, or if it finds a file whose use it does not know.

   `python -m backend.infrastructure.final_bundle_builder --source /app/data --push /tmp/kurtex_push.sqlite3 --output /tmp/kurtex-bundle --release-sha <commit> --writers-stopped --deployments-drained --review "<where the check is written down>"`

   `--archive-only <file>` names a file that the new application does not need. Use it only after looking at the file.
2. Import, without any application credentials: `env -u BOT_TOKEN -u DATABASE_URL KURTEX_RUNTIME=final-import KURTEX_FINAL_IMPORT_ADMIN_URL=... python -m backend.infrastructure.final_import_coordinator /tmp/kurtex-bundle --bundle-sha <bundle_sha256>`. Railway has no read-only mounts, so the coordinator also accepts the sealed copy of the builder (no write permission on any file). The checksums before and after the import decide in both cases. Documents that the old application still kept in JSON files are imported here too; the report lists them under `legacy_documents`.
3. Mobile push import with the tool in kurtex-mobile. The new database is read-only by default, so run it with `PGOPTIONS="-c default_transaction_read_only=off"`.
4. Permission groups: `release_roles` (see release-role-provisioning.md).
5. Evidence: `KURTEX_RUNTIME=release-evidence python -m backend.infrastructure.release_evidence --import-id <id> --manifest <bundle_sha256> --release-sha <commit> status`, then `push`, `contracts`, one `record <check>` for each check that was really carried out, and finally `activate`, each with `--reference`. `activate` opens the database for writes and refuses while a check is missing. `withdraw <check>` takes a check back; the services then no longer start.

CI tests validate bundle binding, tampering and target creation/cleanup; a full frozen production-bundle rehearsal is still required.
