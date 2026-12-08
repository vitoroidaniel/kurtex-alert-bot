# Visual Search Engine v2

Opt-in via PARTS_VISUAL_V2=1 (default off). Serper and Cloudflare Workers AI credentials are reused. SQLite remains authoritative. Model: @cf/moondream/moondream3.1-9B-A2B.

Pipeline: exact part identity -> structured supplier Product images -> restricted image discovery fallback that resolves product pages, never raw SERP photos -> mandatory component vision verdict -> ranking -> normalized SHA256 and near-duplicate hash -> persistent gallery registry. Up to six supplier pages, eight image evaluations per pass, at most two passes; process-level concurrency is limited. No uncertain candidates accepted. User-specified part identity retained. Cache valid remote galleries seven days and snapshot-only galleries 30 days; verdicts seven days. AI Refresh forces a new discovery. Explicit incompatible spline counts, voltage, pin/teeth counts are rejected. Legacy photos are hidden by the API in v2 until their part has a matching verified gallery; raw stored metadata is preserved if a refresh yields nothing. Existing entries can be refreshed on demand.

Snapshots are optional, private, content-addressed and served only to authenticated users. Set PARTS_VISUAL_COPY_DOMAINS to an explicit comma-separated list of supplier domains for which the operator has established copying rights, and enable existing KURTEX_S3_* configuration. Empty allowlist means no copying. Remote URLs remain mutable; only snapshots freeze the verified bytes. Bucket failures do not prevent verified remote results. No agent feedback or manual approval workflow.

Automated regressions only; no live product accuracy benchmark. Verify deployment and environment configuration before activation. Roll back by setting PARTS_VISUAL_V2=0. The previous search remains available for unrelated generic image lookup endpoints.

Existing catalog batch refresh: `python -m backend.ai.revalidate_part_visuals --limit 20 --offset 0` previews the bounded batch; add `--apply` to perform lookups. The command updates only the verified gallery registry, skips valid cached galleries and does not modify technical/price data. No automatic full-catalog paid search is triggered.
