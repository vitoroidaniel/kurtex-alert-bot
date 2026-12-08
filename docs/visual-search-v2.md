# Visual Search v2 pilot

Opt-in via PARTS_VISUAL_V2=1; default off. Requires existing Serper and Cloudflare credentials and access to @cf/moondream/moondream3.1-9B-A2B.

Supplier-first exact product structured metadata, then existing search candidates. Both exact identifier in the title and component vision verdict required. Unstructured search candidates additionally require a recognized supplier domain, exact identifier in its product URL, and manufacturer tokens in the image title. Up to three supplier pages and six image evaluations; parallelism capped at three. HTTPS fetches pin public addresses and validate TLS. Image bytes and pixel count capped. SQLite verdict cache keyed on normalized image pixels, part identity, model and version; no negative cache for provider failures. Only accepted images returned; no fallback on uncertainty. URLs are still remote and can change. Existing catalog rows are not automatically revalidated; refresh re-runs the pilot and replaces its gallery, including with empty results.

Before enabling in production: measure accuracy on a manually labelled set, run staging with actual credentials, verify model output and end-to-end request latency, add persistent permitted-image storage and feedback/review controls. Do not treat vision component agreement as proof of exact fitment.
