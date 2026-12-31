---
name: search-results-performance
description: Improve AnyList search, results, read-model, and multi-user performance while protecting intended relevance, privacy, and stable loading. Use for result features, changes to retrieval/ranking/filtering/pagination/caches/enrichment/loading, RAM/CPU/HTTP/proxy scaling, or benchmark changes across titles, browse, timelines, people, studios, profiles, and future media. Pure label/style edits or existing toggles with unchanged requests and loading behavior do not require this workflow.
---

# Search and results performance

Keep result correctness, privacy isolation, and responsiveness together. Read only the affected source paths and, for measurements, [references/benchmarks.md](references/benchmarks.md) or [references/enrichment-retries.md](references/enrichment-retries.md).

Use the same fixture, profile, database mode, warmup, sample count, and failure
policy for baseline and candidate runs. Save both receipts before making a
performance claim. Report correctness, latency, SQL/provider calls, payload,
CPU/RAM, and cleanup status. A changed workload, candidate-only run, or a
benchmark that skipped its setup failure is not a comparison.

## Optimize outcomes, not the current implementation

Better performance is always allowed. Current mechanisms, budgets, TTLs, and topologies are starting points, not permanent ceilings. Replace or simplify them when a better approach meets the intended behavior.

Evaluate latency, VPS CPU/RAM, SQL/payload cost, provider usage, and result quality together. Fewer SQL or provider calls are useful signals, not absolute goals. Profile where CPU, SQL, or wire bytes actually go before adding complexity.

## Choose proportionate verification

| Change | Required approach |
|---|---|
| Labels/styles, or forwarding an existing toggle with unchanged requests, cache keys, and view lifecycle | Normal focused verification; no full performance analysis. |
| New result feature, specific filter/ranking change, or localized cache/proxy/CPU optimization | Invoke this skill. Trace the affected path, run `scripts/benchmark_search.py` for relevant cases before/after (or live/stress benchmark for runtime/HTTP layers), plus neighboring unit/PG tests. |
| Broad cross-category changes, regressions across categories, or multi-user scaling passes | Expand to the relevant matrix plus concurrency, expiry, failure, privacy, and real-page UI checks. |
| Benchmark or skill documentation changes | Validate the measurement path against the executable harness and run a representative smoke check. |

## Query, RAM cache, and read-model architecture

- **Push-invalidated RAM read models:** When `ANYLIST_RAM_BUDGET_MB > 0`, read-model caches (`read_model_ram.py`, `browse_snapshot_cache.py`, `release_snapshots.py`) divide memory across `PRIMARY` and `READER` processes (`per_process_budget_mb()`) using `zstandard`-compressed blobs. PostgreSQL statement-level triggers (`mt164_rm_ram_notify`) notify `anylist_rm_inval` so warm reads (`game_read_model`, `series_read_model`, `profile_list_read_model`, `title_detail_reader`, `browse_snapshot_cache`) serve from RAM with 0 read-model SQL. Listener disconnects clear RAM and fall back to the 16-byte `_READ_META` revision check.
- **Coalesced rebuilds and boot prewarm:** Debounce/coalesce write-triggered read-model rebuilds (`rebuild_coalescer.py`, `ANYLIST_REBUILD_DEBOUNCE_SECONDS`) with trailing-edge rerun guarantees. Scale 3-tier `pg_prewarm` and boot disk-snapshot preloading (`ram_warmer.py`, `ops/postgres_ram_tuning.py`) from live `shared_buffers`.
- **Short-TTL `GlobalSettings` snapshot:** `settings_store.py` caches `GlobalSettings` in-process for 5s when RAM caching is enabled (outside nested transactions, invalidated immediately on `PATCH /admin/settings`) so warm reads avoid per-request `SELECT global_settings`.
- **Count transferred bytes, not just SQL statements:** Avoid transferring full filmography or JSONB TOAST blobs when compact headers or RAM docs suffice (`contributor_evidence.py`, `overview_query(..., meta_only=True)`). Keep private viewer policy reads focused and request-owned; never share private settings or editor state across viewers.
- **Public payload vs thin viewer overlay:** Keep shared catalog snapshots (`browse/sections`, `page-context`, `title_detail_reader`, `game_read_model`) decoupled from small per-viewer overlays (ratings, tracking, hidden categories) so per-user CPU stays flat under concurrency.

## Multi-worker CPU, codecs, and HTTP/proxy delivery

- **Multi-worker read pool:** Run `uvicorn` with `--loop auto --http auto` (`uvloop` + `httptools`) and `API_READ_WORKERS` (`read_workers.py`). Keep background loops/schedulers on the single `PRIMARY` process; spill `@reader` traffic across `PRIMARY` and `READER` workers via `choose_or_local()` with zero-hop local fallback. Size SQLAlchemy `effective_database_pool()` per worker to stay safely below Postgres `max_connections` across prod/beta/dev slots, and keep dev slots low-priority (`Nice=10`, `CPUWeight=25`, minimal pools).
- **Compiled codecs:** Use `orjson` / `pydantic_core.to_json` (`fast_json.py`) for JSON and `zstandard` for compressed RAM caches instead of stdlib `json`/`zlib` on hot paths.
- **Zero-Astro `/api/proxy/*` fast-path:** `frontend/scripts/api-proxy-fastpath.mjs` (wired into `serve.mjs` and `Dockerfile`) streams authenticated, API-key, Bearer, public-prefix, and enabled anonymous catalog `/api/proxy/*` traffic directly to the backend over a keep-alive HTTP pool—preserving slot-scoped cookies, same-origin CSRF checks, upload byte limits, redirect host allowlists, `sharing/image` CDN headers, and Astro fallback on private unauthenticated routes. Keep any middleware/proxy contract changes in sync across both `api-proxy-fastpath.mjs` and `[...path].ts`.
- **Anonymous SSR & public catalog JSON micro-cache:** `frontend/scripts/ssr-microcache.mjs` micro-caches strictly allowlisted anonymous HTML and public catalog JSON with singleflight coalescing, SWR, `ETag`/`304`, and cached Brotli/Gzip variants. Any non-allowlisted cookie, `Authorization`, `X-Api-Key`, token/stream query param, or `Set-Cookie` forces a full bypass. `serve.mjs` pre-compresses static assets in RAM at startup.
- **Universal `ETag`/`304` and wire slimming:** Backend `http_cache.py` emits weak `blake2s` `ETag`s and 0-byte `304`s on safe JSON reads (excluding streams/auth/admin); frontend `etag-fetch.ts` keeps a viewer-scoped in-memory LRU wiped on account switch/logout. Split heavy initial payloads (e.g. `section`-scoped stats overview), reuse shared `<IconSprite />` symbols, code-split optional modules (e.g. `profile-compare.ts`), and gate mobile prefetches/gallery preloads (no touch `pointerdown` phantom prefetches, `±1` mobile gallery neighbors, responsive `srcset`/`sizes`).
- **Reverse-proxy / Cloudflare hygiene:** Use Caddy `?` (default-if-unset) on cache headers so explicit app headers (such as `/api/proxy/sharing/image` 24h CDN caching) are not clobbered or duplicated. Cloudflare Free/Pro/Business ignores `Vary: Cookie`, so any Cloudflare HTML Cache Rule must explicitly bypass when `token=`/`anylist_` cookies or `Authorization` headers are present.

## Provider retrieval, enrichment, and failure semantics

- **Reject exclusions before fan-out:** Apply known adult, anime, category, runtime, popularity, and mobile-only exclusions before expensive detail fetches. Preserve unknown, partial, verified-empty, and failed states—never treat missing evidence or a timeout as a verified negative, and never cache a provider outage as an empty result.
- **Singleflight and bounded concurrency:** Coalesce concurrent cold fetches and bound upstream concurrency across `tmdb.py`, `tvdb.py`, `mdblist.py`, and `catalogue_providers.py` so stampedes collapse into one upstream call. Scope auth/credential failures to the caller; share completed public evidence across viewers. A departing caller must not cancel another subscriber's needed work.
- **Contributor eligibility:** Quick-search needs a qualifying-work witness rather than a full count. People share combined credits across actor/crew; studios use popularity-sorted samples of at most two discovery pages per media kind, parking positive partial samples and resuming retained pages when a stricter viewer policy needs more evidence. Worker policy projections stay batch-owned, never public.
- **Curation vs explicit filters:** `Show all` bypasses personal popularity/runtime/category curation without changing saved settings or explicit filters; adult/anime rules remain enforced. MDBList ranked feeds already supply curation and skip TMDB popularity/vote floors only.
- **Chronological & progressive stability:** Give each primary premiere/season a logical identity surviving date/country refinements without collapsing legitimate rereleases. Finalize bounded chronological windows before paging so cached copies cannot reappear. Keep title ranking stable while background contributor eligibility polls settle. Invalidate stale tab/view/sort requests and clean up observers/timers on navigation.

## Games discovery, detail, and contributor pipelines

- **Mobile & Steam exclusions:** Exclude verified mobile-only games and mobile ports (exact IGDB platform evidence, including Legacy Mobile Device) before corroboration, company ingestion, or card publication while keeping mixed PC/console titles and handhelds. Exclude verified Steam software IDs (exact GetAppList feed, 1-day cache with failure cooldown) before IGDB/achievement fan-out. Every newly imported game membership requires a canonical IGDB identity; Steam Store redirect fallback runs only after a fresh complete IGDB miss with no existing mapping/exclusion.
- **Progressive detail & portraits:** Paint primary game metadata and saved artwork first; request missing portraits for visible people, exposing character art and extra galleries on demand. Reuse known TMDB identities before IMDb lookups, bound portrait concurrency, coalesce overlapping people, and never let background portraits replace usable mounted artwork.
- **IGDB search & batching:** Route IGDB text searches through the ordinary games endpoint (never inside multiqueries). Share compatible exact-name/filter branches in up to 10-query multiqueries using the bounded collector window without truncating aliases/editions or merging distinct candidate scopes.
- **Cold contributor & company pipelines:** Initial `game_bulk` publishes compact provisional headers within its foreground deadline; normal verification retires settled candidates. Share 250-credit filtered IMDb pages via the 5-minute `game_person_source` cache. Persist shared per-title mapping outcomes in sorted IMDb-ID order to prevent concurrent upserts from deadlocking. Keep demand-ordered `SKIP LOCKED` worker claims, transaction-owned IGDB rate slots (2 background + 1 reserved `DIRECT` slot, 300ms spacing, shared cooldowns, lock released before HTTP), and independent credit vs person-identity polling states.
- **Active quick-search demand:** Expiring per-viewer/window/generation demand promotes shared canonical jobs and provider tickets; replacing/cancelling one query preserves sibling subscribers. Warm polls skip settled evidence and portfolio jobs.
- **Shared scheduling:** Keep automatic-only relevance/release-watch work out of foreground priority lanes and respect the automatic mapper stop switch. See [references/enrichment-retries.md](references/enrichment-retries.md) for retry/backoff/deferral rules.

## Verify and maintain

Run `scripts/benchmark_search.py` before and after covered search/results changes with equivalent fixtures/profiles, plus neighboring tests. Compare result identities/order, pagination, pending states, SQL/provider counts, and payload bytes alongside latency. For CPU/RAM/HTTP scaling changes, also measure off-box realistic multi-user load and VPS `/proc/<pid>/stat` CPU breakdown. Keep raw benchmark artifacts in a Git-ignored folder, never point tests at preview/beta/production databases, and keep this skill and [references/benchmarks.md](references/benchmarks.md) concise and in sync with the executable harness.
