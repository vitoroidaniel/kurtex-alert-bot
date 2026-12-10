# Independent encrypted recovery

The existing Railway primary snapshot and restoration drill continue unchanged. The optional offsite job runs after the hourly verified primary backup; external outages must not block application startup. It is disabled unless explicitly configured.

## Provision independently

Create a private S3-compatible bucket in a separate provider/account. Restrict access to the backup prefix and grant only the permissions required to upload, list, read and, when used, verify retention. Do not grant the production writer deletion or bucket-policy administration permissions.

Set these backend Railway variables using the provider's credential manager, never in Git or chat:
- KURTEX_OFFSITE_ENABLED=1 (set last)
- KURTEX_OFFSITE_ENDPOINT, KURTEX_OFFSITE_BUCKET, KURTEX_OFFSITE_ACCESS_KEY, KURTEX_OFFSITE_SECRET_KEY
- KURTEX_OFFSITE_REGION, KURTEX_OFFSITE_ADDRESSING as required by the provider
- KURTEX_OFFSITE_ENCRYPTION_KEY: 32 cryptographically random bytes encoded as 64 hex characters. Keep an independent protected copy in a password manager or recovery vault; losing this key makes the encrypted archive unrecoverable.
- KURTEX_OFFSITE_LOCK_DAYS: 30–3650 for a provider that supports S3 Object Lock COMPLIANCE mode, or 0 for encrypted backups without verified object lock. Enable Object Lock at bucket provisioning. Provider-native bucket-lock policies not exposed through this API require separate validation.

Never enable external mirroring until the destination, key escrow, access policy and retention behavior are reviewed. An external endpoint alone does not prove independent ownership.

The job copies verified SQLite snapshots and original attachments (both retained local files and original objects in the primary attachment bucket). Attachment processing is bounded and incremental; check pending/oversized counts. The supported original naming pattern is case-id/file.ext. Derived thumbnails and previews are excluded. The application does not delete offsite objects. Configure an independently governed retention policy and cost alerts; do not assume lock means automatic expiration.

## Verify and recover

1. Confirm a successful [OFFSITE BACKUP] VERIFIED log and inspect the offsite status in the existing database backup API. A configured provider is not proof that a recovery point exists.
2. In an isolated recovery machine, retrieve the encrypted manifest object and referenced encrypted database objects using independent provider credentials.
3. Set KURTEX_OFFSITE_ENCRYPTION_KEY to the key for that archive and call the offline decrypt helper, supplying the exact object key as authenticated associated data:

    python -m backend.storage.offsite_backup decrypt <local-encrypted-file> <new-output-file> <exact-object-key>

4. Decrypt the manifest first, then use each manifest record's plaintext SHA-256 to verify its recovered file. Check SQLite integrity, case counts and financial totals on the recovered copy. Recover attachment originals by case/file path and content hash. Validate attachment availability against the recovered database; some oversized or pending files may be absent.
5. Test the complete application with an isolated database and separately provisioned secrets. Do not replace a running production volume or restore stale auth/session databases automatically. Follow a reviewed cutover plan and preserve the current production state before any restoration.

The encryption helper refuses to overwrite existing output and rejects tampered data. Keep old key versions independently when rotating the key; existing encrypted objects still require the old key.

No production external provider has been provisioned by this code. Test with an isolated bucket before activation.
