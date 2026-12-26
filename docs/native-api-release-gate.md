# Native API release gate

The production WSGI composition factory is `api.native_app.create_production_app`. It is not the current Railway preview entrypoint. It rejects rehearsal databases and requires the exact final database/import/manifest/release SHA and independently verified acceptance evidence. No code in the application creates or upgrades that evidence; an operator records it with the separate `release_evidence` tool (see final-import-bundle.md).

The final deployment runner must supply the existing session key, Telegram authentication token, explicit bucket adapters for workspace and AI/support originals, Redis presence, AI provider, live parts search, authenticated private bot telemetry and a real readiness probe. It must verify both read and write contracts, not just route names. All ten new routes require provider/permission/response-parity tests. Local support uploads, native AI media/external research and any remaining explicitly unsupported provider paths must be addressed before setting runtime_providers_verified.

The release evidence record must include the complete verified_api_writes array of [HTTP method, Flask endpoint] pairs, matched against the actual registered routes, and every flag in native_release_gate.CHECKS. Tests cannot promote their evidence. The final release runner must verify this evidence with production integrations, backup/restore and post-cutover recovery.

The production factory uses normal Flask exception handling (TESTING is false), retains session, permission and CSRF guards, and checks readiness separately from liveness. Do not route agents to it until the final cutover runbook has passed. No Railway setting, production database or traffic route is changed by this commit.
