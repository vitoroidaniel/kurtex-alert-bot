# Kurtex Engineering Foundation

This first phase is deliberately **report-only for existing technical debt**. No runtime, database, dependency manifest or deployed asset changes are included.

Run from the repository root:

    python tools/engineering/audit.py --output /tmp/kurtex-audit.json
    python -m unittest discover -s tools/engineering -p 'test_*.py'

On a clean Git checkout, compare with a known base commit using --base COMMIT. After owners review the baseline, opt in to --enforce to reject new or growing oversized files and source errors. Do not mechanically split files to meet limits. Split by responsibility, preserve API contracts and behavior, and review performance with real measurements.

The report ranks 30 editable files, lists all oversized source files, approximate Python function decision complexity, CSS !important counts, lexical cross-file duplication candidates and missing literal static references. Generated output and vendor assets are not editable source. Duplicate windows and static references are candidates, not proof of dead code or safe deletion. Dynamic asset paths and runtime-volume files are not covered. No application data is read; do not run this audit on a production volume.

CI uploads report artifacts and runs the audit's own isolated fixture tests. Advisory lint reports do not fail a release while existing violations are assessed. Existing repository tests remain independent. Never delete a legacy endpoint, migration file or asset without a verified consumer map, tests and rollback plan.

## Refactoring contract

- Keep data and financial compatibility; preserve authorization and HTTP contracts.
- Use domain services and repository interfaces rather than moving monoliths wholesale.
- Prefer shared tokens, components, request lifecycle and accessible UI states; preserve light/dark visual parity.
- Do not add mutable business JSON. Keep API JSON, build manifests and reference seeds when appropriate.
- PostgreSQL migration and service split require verified backups, exact reconciliation, isolated integration tests and a controlled cutover.
- Benchmark before and after performance changes. This audit is static analysis, not proof of latency or uptime.

Next: baseline CI results, prioritize high-complexity routines, extract server routes with parity tests, resolve stale assets, and introduce semantic UI components. Tighten gates only after existing debt has an agreed baseline.
