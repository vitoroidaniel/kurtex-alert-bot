# Kurtex 2.x — modernization sequence

## 2.0 — Release integrity first
- Preserve the current production rollback branches and legacy volumes.
- Close feature-parity gaps with owner-scoped, bounded provider adapters; explicit errors are preferable to invented evidence or silent loss of functionality.
- Re-pin gateway CI to the same backend SHA. Require a combined desktop/live-board/mobile run with authenticated repository checkout. Separate successful workflows do not substitute for combined validation.
- Resolve the two historical support originals and adjudicate the two empty Telegram media identifiers from the retained candidate against the frozen source.
- Complete operator-controlled final bundle, protected role provisioning, all provider-dependent behavior, exact data and financial reconciliation, recovery and activation acceptance. Do not fabricate evidence flags.
- Confirm the actual final runtime with separately scoped credentials and private origins. Keep the write freeze until approved; no rollback to stale SQLite after native writes.
- Keep current UI; no framework replacement during migration.

## 2.1 — Legacy cleanup after acceptance
Inventory live routes, assets, service start commands and imports. Retire the legacy server and SQLite business repositories only after native parity and production recovery are accepted. Retain archive readers/importers, recovery tools, original volumes and rollback anchors according to retention policy. Remove stale mutable JSON runtime dependencies, not legitimate static manifests. Audit identical generated bundles for all URL references, build manifests and service-worker caches before consolidation. Remove temporary diagnostic services after saving non-sensitive evidence. Verify no code path can silently fall back to the archived business database.

## 2.2 — Incremental TypeScript (no Angular rewrite)
1. Establish strict TypeScript compiler and CI with narrow typed entrypoints and a baseline of existing browser contracts.
2. Define shared versioned API contracts, response validators and domain types (case, actor, permissions, expense, attachment, lane, sheet).
3. Implement typed transport with credentials, cancellation, deduplication, bounded retries and error handling; don't retry mutations without idempotency.
4. Separate feature-owned state, rendering and lifecycle from network and shared utilities. Migrate low-risk screens before Live Board and Fleet Sheets.
5. Use strict null checks and no implicit any for migrated modules; retain legacy adapter boundaries until converted.
6. Measure bundle delivery, startup, memory, permissions and accessibility. Roll back a single feature instead of replacing the entire frontend.

## 2.3 — Shared frontend components
Use a single design-token source for light/dark themes and shared accessible primitives: buttons, dialogs, menus, tabs, fields, date controls, table/grid cells, badges, loading and empty states. Each component owns its CSS, events and cleanup, receives typed properties, and cannot directly mutate another feature's state. Extract shared primitives incrementally from real UI. Use Storybook or equivalent isolated examples only if they provide testable value. Verify behavior on desktop and mobile before removing compatibility styles.

## Code-quality backlog
- Backend: split parts_ai_lookup transport, search/price normalization, matching and synthesis; split large integration rehearsals by feature. Keep API response and import schemas stable.
- Frontend: eliminate duplicated generated files via dependency inventory; move from concatenated source to entrypoint-based delivery and lazy-load heavy features. Audit template-embedded scripts, event subscriptions and global state.
- Stability: investigate increasing browser document counts; check long-lived tab navigation and synchronization (not merely reload heap). Test mixed reads/writes and distinct agent identities. Target p95 < 200ms reads and < 500ms writes; current synthetic benchmarks are not proof.
- Security: test actual restricted runtime credentials, origin exposure, history secret scanning, stored XSS and backup access; monitor security events.
- No phase is marked complete by this document. Final release pins must be refreshed after each code change and all critical gates are reviewed.
