# Real production backup restoration and PostgreSQL archival reconciliation

Observed 2026-12-10 UTC. Recovery deployment `2aaffd0a-ec47-416f-9721-45387e2d8e6b` and isolated rehearsal deployment `a85c6987-a2d7-48ba-bac0-18f1b43f2eeb` both reported SUCCESS. Source recovery point created 2026-12-10T16:57:22.960861+00:00.

- 12 SQLite databases restored from private backup objects and verified against their manifest.
- 64 tables (including SQLite sequence state), 30,388 records, 6,976 cases.
- Zero reported source foreign-key violations.
- Exact typed-record byte reconciliation and aggregate case financial integer-cent parity passed.
- Isolated temporary PostgreSQL database removed after verification. The active application database was not changed.
- Original external attachments, global multi-database write-freeze consistency, native application repositories, non-database mutable file coverage and rollback after PostgreSQL writes are not verified.

## Previously unmapped source domains

- attachment_bucket_migration.sqlite3: verified (573)
- mobile_auth.sqlite3: mobile_codes (0), mobile_tokens (0)
- web_account_codes.sqlite3: web_code_messages (0), web_codes (0)
- web_remember_grants.sqlite3: grants (5)
- web_sso_codes.sqlite3: codes (0)
- Core database: parts_import_jobs, parts_manual_import_lock, parts_manual_items, parts_manual_photos, parts_visual_assets, parts_visual_gallery.
- Parts Manual item count 56; photo records 8. Attachment metadata count 565.

This is evidence of real-data archival transport and backup restoration, NOT authorization to cut over. Source was a periodically created recovery point, not a final write-frozen snapshot. No fake records were created by either service. The recovery verifier continues to run daily. Do not merge the dedicated runtime branch's Railway configuration into the bot's deployment configuration.

## Native domain reconciliation and original file verification

Native rehearsal deployment `170ff3f7-185c-4f77-b497-7bec01b85ea9` completed successfully on the same real recovery point. All six domain importers passed exact reconciliation (cases, core, sheets, security, auxiliary, AI). All 12 observed databases were included. The isolated temporary PostgreSQL database was deleted after verification. No synthetic rows were inserted. Native schemas remain rehearsal schemas; runtime write parity and final source freeze are not established.

The read-only attachment verifier subsequently streamed all 565 referenced workspace originals (including version references where present) from the object bucket. All 565 matched their recorded historical SHA-256 and expected size; the backup ledger contained 573 receipts. No object was written or deleted. Telegram media, support files and other external media are outside this check. This does not verify a future cutover snapshot or restoration of all non-database files.

## Repository read-path verification

The subsequent isolated native run verified the new PostgreSQL case and Fleet Sheets runtime schema preparation (including indexes, constraints, defaults and historical case event sequences), and read contracts against the same real backup: 6,976 cases paginated with exact canonical records, 3 active Fleet Sheets with 152 rows in original order and matching revisions/audit cursors, and 4 active Smart Lists with 51 entries in original order. All six domain migrations passed again. No mutation methods were invoked and no generated business records were created. The temporary database was removed. Read parity is not evidence of write parity or production authorization compatibility.

