# Benchmark selection and interpretation

For the first local quick-search response, enable `LOCAL_SCREEN_SEARCH_ENABLED`,
`LOCAL_IGDB_AVAILABLE` and `LOCAL_CONTRIBUTOR_SEARCH_ENABLED` in the disposable
benchmark environment. Run `scripts/benchmark_search.py` with
`--case quick_local_titles --case quick_local_names --case quick_local_studio`.
These cases exercise the authenticated route with synthetic title, typo and
studio hits. Each must return results without providers or writes. Compare cold
and repeated timings separately. The existing contributor cases include
provider misses and verification work. The small fixture does not establish
latency on a full catalogue or include browser and network time.

With the same three flags, measure the first curated Browse grid response using
`--case browse_local_movie --case browse_local_series --case game_browse_local`.
These exercise the existing Browse routes with `preview=true`. Curated and
floor-disabled runs require hits, while Show all must skip the preview. All
three modes must avoid providers, writes and continuation cursors. Compare
full-page `movie_genre_score` and `game_browse_partial_search` separately with
local flags off because the latter exercises a controlled provider continuation.

Season activity presentation uses `--case screen_activity_profile`, which reads
the real screen profile activity projection with twelve season milestones. Pair
it with `screen_list_complete_series` and `screen_list_window_series` when the
list editor write path changes. Compare SQL/provider counts and response bytes;
the season pointers and rating snapshots intentionally change presentation.

## Live actor portfolio baseline, 10 November 2026

Pinned baseline `c58cb540` and the retained connection/write/retry changes ran
sequentially on the VPS using actual IMDb, IGDB, Wikidata, Steam and TMDB
responses. Each run created its own disposable database and admitted the normal
contributor route, bulk worker, person projector and discovery workers. Public
source caches and automatic mappings started empty. Mercer retained the two
existing reviewed mappings for White Knight Chronicles II and Warframe: Tau.
These backend observations poll the full contributor route once per second and
include worker idle turns. Browser rendering and optional game-detail hydration
are outside this measurement.

| Measurement | Baseline | Retained changes |
|---|---:|---:|
| Mercer, first 246 works | 3.878s | 3.977s |
| Mercer, all verification settled, 258 works | 259.480s | 194.664s |
| Mercer, observed SQL reads / writes | 14,150 / 5,990 | 12,648 / 5,574 |
| Mercer, provider HTTP requests | 226 | 229 |
| Will de Renzy-Martin, first 53 works | 2.956s | 4.013s |
| Will, all verification settled, 54 works | 47.037s | 42.689s |
| Will, observed SQL reads / writes | 2,730 / 1,292 | 2,648 / 1,237 |
| Will, provider HTTP requests | 53 | 53 |

Both complete canonical fingerprints, including titles, release dates, roles and
character labels, match. Mercer acquired 300 source records covering 296 titles.
Will acquired 59. A second Will sample with the retained code settled at 82.694s
after a retry cooldown, with the same 54-work fingerprint. Treat these as small
live samples with provider variation. Fewer polling reads partly follow the
shorter observation period. The HTTP count includes OAuth token acquisition,
whose process cache differed between the Mercer samples. This is no claim of
universal provider-call reduction or a page-paint percentile.

Retain absolute retry deadlines from the failed attempt through a long source
pass. Legacy relative delays are converted once. A pass that outlasts its
cooldown may resume immediately, while a future provider/cache deadline still
applies. Sorted mapping outcomes use one bounded upsert per turn. Normal
long-lived discovery workers share and close their HTTP client.

Two extra experiments were rejected. Fixed 20-title reverse-lookup windows
increased the live Mercer run to 304.230s with identical final membership.
Splitting compatible filter aggregates into five-query transports improved
standalone IGDB probes from 6.838–8.160s to 3.593–4.232s with identical candidate
IDs, but the complete Mercer run took 199.111s and added requests. Keep the
existing ten-query collector until an end-to-end comparison demonstrates a win.
Raw JSONL traces and rejected experiments remain in the ignored
`.local-design/actor-live-*.jsonl` files.

The isolated 60-work `game_person_cold` control retained the complete fingerprint,
24,124-byte public response and 120 logical IGDB queries. At 50ms, baseline and
retained runs took 11.306s and 11.210s, with 1,462 reads, 75 provider calls and
1,053 versus 1,000 write statements. At 750ms they took 26.838s and 28.517s.
The latter retained run fragmented one filter batch, using 76 rather than 75
physical requests and 1,001 writes. Both warm checks retained 11 reads with zero
provider calls or writes. This control demonstrates the batched-write saving,
while its successful all-title fixture does not exercise retry-deadline recovery
or the long-lived worker's HTTP connection reuse. Competing and overlapping
pipeline cases at both provider delays retained their complete fingerprints.

Enrichment retry changes use `game_ratings`, `game_metadata` and `game_offers`
for cached-read identity, SQL, provider and payload comparisons. These cases do
not exercise failed workers. Pair them with `test_enrichment_retry`,
`test_game_ratings_pg`, `test_game_achievements_pg`,
`test_game_imdb_enrichment_pg`, `test_screen_character_art_pg` and
`test_data_health_pg`, `test_game_info_pg`, `test_game_offers_pg` and
`test_game_metadata_pg`: verify release gates, independent component cooldowns,
changed-identity recovery, last-good data, cancellation and unchanged provider
restriction/outage backoff. Explicitly advance component failure deadlines as
well as job deadlines when forcing a retry in controlled tests. Failure writes
now persist each component's retry evidence; warm reads still perform no writes
or provider calls. See [enrichment-retries.md](enrichment-retries.md) for the policy.
The mapping cases install the real mt070 generation/reference tables in their
disposable schema before timing; these models use a separate metadata registry
and are not created by the shared statistics fixture's `Base.create_all`.

Run commands from the repository root. The maintained harness is `scripts/benchmark_search.py`; it uses real ASGI routes and PostgreSQL with controlled provider responses. Follow its current CLI and case list when they differ from this reference, then update this reference.

For full comparisons of current revisions, run the same harness in two source snapshots. The legacy `--baseline-ref` switch replaces selected modules only and assumes historical response contracts, including a 30-person cast. The default matrix installs the Games list facts and mapping tables before measurement.

## Safe setup

Set `STATISTICS_TEST_DATABASE_URL` to an existing **disposable** PostgreSQL database named `anylist_test...` (or the dedicated fixture at `:55449/catalogue_test`). If none is running locally yet, start an ephemeral local Docker `postgres:16` container on a free loopback port, create a database named `anylist_test...`, run the tests/benchmarks, and remove the container afterward—do not skip PostgreSQL tests or benchmarks when Docker is available. The shared `backend/tests/test_statistics_pg.py` fixture creates/drops a random schema and rejects normal application database URLs. Do not point it at preview/`beta`/production or put credentials in the skill, Git or output logs. Use the project's Python environment and dependencies (from the main checkout's `.venv` when running inside a git worktree).

Use a verified Git-ignored output folder. `.local-design/search-browse/` was used for the October 2026 analysis, but its exclusion is local to that checkout; check `git check-ignore` and add a local `.git/info/exclude` entry if needed. The skill must not depend on those historical files being present.

## Select relevant cases

Use `screen_actor_works` and `screen_crew_works` for filmography changes. They
exercise the real contributor route with overlapping saved and provider series
credits, including TVDB Talk Show evidence. The actor case seeds season cards for
half the series; the crew case isolates category filtering. Compare totals and
result identities as well as reads, provider calls, and response bytes. Season
publication changes dates and ranks intentionally. Neither case runs background
acquisition. The contributor PostgreSQL tests cover a provider rate limit,
checkpoint recovery, excluded categories from either source, and stable
pagination when a new season card is published.

With 250 series and 50 ms simulated provider latency, the November 2026
comparison removed all 23 excluded talk shows in both curated filmographies.
Show all retained 250 works. Actor warm medians were 79.52 to 93.29 ms with
14 to 16 reads, while crew was 89.78 to 90.15 ms with 15 to 16 reads. Both kept
one cold profile request, zero warm provider requests, and zero writes. The
season-rich actor response grew from 11,132 to 16,542 bytes. These are controlled
ASGI timings. The browser still needs to download and decode selected artwork.

Trusted `--baseline-ref` comparisons load the affected contributor identity/details and IMDb person-component modules as well as search/evidence modules. This does not restore ProviderHTTP, shared provider admission, provider-discovery adapters or workers. For scheduler changes, replay the full task-start tree in an isolated archive/checkout with the same disposable fixtures; a mixed-module baseline cannot establish historical scheduling behavior. Run `game_person_cached` separately from `game_person_availability`: the latter adds a TMDB identity to the shared fixture, changing whether the former needs a TMDB profile request. Keep that fixture distinction explicit when interpreting cached-read checks.

`game_person_cached` seeds the current person-component version, a fresh completed automatic-discovery attempt for its cached IMDb source generation and a fresh unresolved person-identity check. It measures repeat page reads after discovery, including a compact discovery-job header when source identities remain unresolved and a small identity-check field from the same component read; it does not measure first admission or provider mapping latency. The initial fetch-to-discovery/identity handoff, bounded continuation, cancellation, failures and identity/exclusion correctness are covered by `test_game_imdb_discovery_pg`, `test_game_imdb_discovery_source` and `test_game_person_identity_pg`. Keep initial admission separate from this zero-provider, zero-write cached-read workload.

`person_tab_availability` checks the combined Acting and Staff response against the existing `game_person_availability` single-role control. Both use compact evidence headers and assert zero provider requests and writes after verification. The combined case checks the same Games-positive actor and a verified-empty Staff role against an existing saved layout. People server renders request one compact layout read, and the background route writes only when definitive evidence changes. The PostgreSQL tests cover expiry and newly published credits, as well as the cold IMDb backoff path where local credit and independent TMDB identity evidence can still publish.

`game_company_cached` includes the compact studio media snapshot used by server rendering. `game_company_availability` seeds the same saved Games selection so its cached read can still assert no writes or provider calls. For a studio without a TMDB link, one indexed catalogue query checks movie and series participation for both paths. Missing provider links and absent local credits make that media view currently unavailable. The same rule applies to missing IMDb person or IGDB company links. These observations are derived from current links and credits, independently of the provider lookup and retry schedules.

Games People links use the same bounded, viewer-scoped navigation cache and intent prefetch as screen People links, subject to Games approval. Cold People navigation keeps the current page visible while the destination loads. Repeat visits can render cached HTML while the normal navigation revalidation fetch runs in the background. The browser check measures click-to-content and distinguishes a blocking document request from that background fetch.

The Games portfolio query shares one credit projection for counts, the membership digest, the displayed window, and its captions. Parent grouping is limited to credited children and still checks all active targets for conflicts. Compare `game_person_cached`, `game_contributor_pages`, and `game_company_cached` for credit membership, paging, SQL reads, and payload size. Browser cold access also measures the cost of the deployed catalogue's unrelated relationships and navigation overhead.

Actor expansion-only credits use the expansion's identity, artwork and release date. A direct base-game acting credit still suppresses its expansions; other child participation keeps its existing parent grouping. Contributor cards carry a viewer-specific base-list eligibility flag for expansion hover controls, using one bounded membership query only when expansions are displayed. The disposable contributor route tests cover this behavior; `game_person_cached` and `game_contributor_pages` remain large cached-read controls for SQL, provider, payload and paging regressions.

Contributor pages warm the sibling Games or Movies & Series first page only after a 180ms mouse or keyboard dwell on its enabled domain control, respecting network saving preferences. Warming shares its private read with a tab click and retains the current list scope. Superseded filter consumers cancel an unused read; other consumers and intent warming retain ownership. Invalidation, eviction and navigation abort owned reads and clear the page-local cache. Background game revisions reconcile the mounted pagination window automatically, preserving keyed cards, pending writes, focus and a visible scroll anchor. Availability polling stops once all domain choices are known. Browser checks must cover direct game-to-screen switches, final-revision arrivals overlapping edits, pagination, and navigation cancellation; the backend cached-page cases do not measure sibling warming or browser reconciliation. Existing IMDb identities bypass unrelated TMDB profile acquisition on Games reads; `test_game_contributor_works_pg` checks that path. Discovery indexes prioritize newest known release years without truncating source records.

Run `game_credits` separately from Games search/browse cases when measuring only the cached credit projection. Combining them gives the shared first-game fixture an IGDB identity and can admit unrelated primary metadata hydration, including its wait budget. Report that combined workload explicitly rather than interpreting its latency as credit-projection cost. The source tests also cover bounded exact-ID Wikidata statement-search recovery, independent WDQS/Action API cooldowns and verification against actual claims; the cached-person benchmark does not exercise that fallback.

Normal Games Browse cases establish ranking, pagination and request cost with usable source observations. They do not seed a recently fetched ranking whose provider timestamp has expired. `test_game_ranking_cache_pg` covers that recovery separately: unusable observations must await a shared refresh, usable stale rankings may paint immediately, and failures preserve cooldowns without presenting outdated evidence.

Profile image uploads are permanent assets in the existing avatar backup store; gallery backgrounds retain canonical provider URLs and use the shared image cache only when enabled. `game_list` and `game_details_cold` check the primary read boundary, while `test_profile_images`, `test_backup_avatars`, and `test_share_preview` cover upload decoding/cropping, provider cache keys, privacy, and durable uploads. These benchmarks do not measure image encoding or browser file selection; verify upload and crop flows on the real settings page.

Games discovery excludes IGDB's Erotic theme by default, independently of age ratings. The viewer preference is read as one JSON field per HTTP request; paginated aggregate cases therefore add one read per page. Public candidate caches retain content classification, while composed pages/cursors include the visibility policy. Normal benchmark fixtures contain no erotic candidates; `test_game_content`, `test_game_content_pg` and the focused Browse test verify intended exclusions, opt-out, viewer isolation, pagination and rejection before critic enrichment.

| Affected path | Useful existing cases |
|---|---|
| Title retrieval/ranking/runtime | `movie_exact`, `movie_typo`, `series_exact`, `combined_titles`, `empty_query`, `runtime_timeout` |
| Explicit filters | `movie_genre_score`, `date_genre_score`, `movie_streaming`, `movie_cinema`, `movie_released`, `series_airing`, `series_returning`, `series_finished`, `series_cancelled` |
| Browse sections/sorting | `default_sections`, `series_sections`, `grid_popular`, `grid_trending`, `grid_score`, `movie_oldest`, `movie_alphabetical` |
| Dates, timeline, country release evidence | `movie_newest`, `movie_upcoming`, `series_upcoming`, `timeline_text`, `cinema_rereleases`, `details_then_timeline` |
| Contributor discovery/eligibility | `actor`, `crew`, `studio`, `negative_studio`, `people_combined`, `all_contributors` |
| Pagination/refill/options/failure | `page_two`, `sparse_viewport`, `filter_options`, `provider_failure` |
| Personal Games lists | `game_list_complete` (full collection for local filtering), `game_list`, `game_list_page_two`, `game_list_genre_year`, `game_list_status` (bounded API pages; full-collection facets/status counts; no provider requests) |
| Game favorites/profile activity | `game_favorites`, `game_favorites_page_two`, `game_activity_profile` (bounded private-safe projections; no provider requests) |
| Games browse | `game_browse_preview`, `game_browse_grid`, `game_browse_pages`, `game_browse_genre_platform`, `game_browse_timeline` (real source adapters, durable public page/reference/ranking cache and compact private projection; controlled IGDB payloads/50ms delay bypass the HTTP transport and budget layer. Cold caches reset per case; warm reads reuse public pages. The pages and timeline cases measure both first and next page and reject missing/repeated candidates. Text timelines finalize at most 1,000 raw search candidates before chronological paging; reaching that window is explicit partial coverage. The timeline case also asserts release-date order across both pages.) |
| Game cast/character detail projection | `game_credits` (real Games credits handler mounted under the benchmark tracking prefix; 30 performers, 100 characters including unvoiced appearances, 90 work-scoped links and sizeable stored statement evidence. Asserts the 24-person preview, 72 associated performances, all 100 characters and no raw evidence in the public payload. No provider requests.) |
| Game person portraits | `game_portraits` (real approved POST route; eight missing portraits, four known TMDB identities and four IMDb identities. Half have TMDB portraits; the other half share one IMDb fallback batch. Cold profiles reset durable portrait evidence; warm samples must reuse it. Controlled TMDB transport and IMDb batch calls use `--provider-delay-ms`; browser image loading and real upstream latency are excluded.) |
| Cold Games people/studio portfolios | `game_person_cold`, `game_company_cold` (run separately from other cases). Each creates an isolated disposable schema and acquires 60 works. Person acquisition uses two controlled IMDb pages, real durable discovery/candidate/matching/binding/publication code and a real `GameBrowseSources` with controlled IGDB transport and empty Wikidata reverse results, forcing full title-match acquisition. The company case controls already-normalized 25-work source pages and measures real portfolio ingestion/publication; it does **not** benchmark live IGDB queries, gallery transfer, or parent traversal. Both verify all cursor pages have distinct expected titles, report a fingerprint covering the whole portfolio, and assert the final warm read has no provider calls or writes. `first_works_ms` measures publication observed by an ASGI read for people and the first committed page for companies; `ms` drains acquisition/publication. SQL counts also include final pagination validation; `warm_ms`/`warm_db_reads` are separate. Fixed worker sleeps and browser polls are excluded. One cold sample per selected case; normal `--rounds`/curation profiles do not apply. |
| Competing Games discovery jobs | Run `game_people_pipeline` or `game_people_pipeline_shared` individually. By default each seeds two pre-indexed 12-work IMDb careers (`--pipeline-people 1` isolates a single scheduled career; `3` checks three careers), then runs the actual discovery scheduler and a concurrent person projection worker against disposable PostgreSQL, real cache leases and real `ProviderHTTP.lane` accounting/intervals, with controlled HTTP bodies/delay. The shared case uses identical games for both people. Each progressive publication must contain the newest source-year prefix; final participation identities/roles and canonical deduplication are checked. `first_works_ms`, `complete_ms` and `publications` measure database participation becoming usable, excluding initial IMDb acquisition, browser/ASGI rendering and optional person identity resolution. SQL reads include the 20ms observation/projector polling and vary with runtime; they are not per-route query budgets. Continuation-only workloads must stay within two background IGDB positions; DIRECT has a third reserved position and may borrow either background position. Test foreground admission with both background requests held across independent dispatchers, preference for the reserve, borrowing and the three-request total cap. No request may reserve a future upstream start. This replaces the initial single-background-position policy that regressed isolated continuations. IGDB start spacing must retain shared cooldowns; slow HTTP does not require a second full interval after completion. Verified source-order prefixes may publish before sibling acquisition completes, so compare first-publication counts as well as times and keep complete-career fingerprints unchanged. Baseline replay uses the old serial tick loop when `serve` is absent, preserving successful-work/idle cadence. These cases run once per invocation; `--rounds` and curation profiles do not apply. |
| Game primary details and regional offers | `game_details_cold`, `game_offers` (controlled primary/character provider latency and a cached regional price projection). These cases establish response correctness, SQL and payload cost; they exclude browser startup/poll delays and the price scheduler's idle wait. Cold primary worker checkpoints can overlap SQL accounting. Verify skeletons, warm SSR reuse, primary publication and price-worker wake/concurrency separately in browser and focused tests. |
| Cold series resolution, primary readiness and background episodes | `series_resolve` explicitly selects a twelve-season, 96-episode TMDB series. Measures metadata-only POST resolution, the lightweight detail GET (`episodes=false`), then the independent Seasons request until complete. `primary_ready_ms`, `primary_provider_requests`, `primary_db_reads`, `primary_db_writes` and `primary_payload_bytes` distinguish usable primary metadata from the complete `ms`/SQL/provider/payload measurements. Assert the synopsis, all seasons/episodes and absence of episode rows from the initial response. Fingerprints include complete episode order/dates/runtimes/viewer state without generated local IDs. Cold samples remove only the fixture's title/show/episodes; warm reads retain cached editor totals/positions without loading episode descriptions/artwork. This is controlled ASGI/SQL, excluding browser paint, live providers, image decode and cast enrichment. `--baseline-ref` restores core modules only; replay the full historical tree when comparing route/protocol changes. The earlier 10.6→3.8s concurrency comparison measured all episodes before opening; the later background protocol reports primary readiness separately and intentionally performs an additional request/job bookkeeping. Do not equate the two payload/work boundaries. |
| Games quick-search candidates | `game_search` (50 controlled upstream candidates, eight result cards, one identity projection; upstream candidate reads are mocked and counted once per request, so this case does not establish IGDB response-cache/coalescing behavior) |
| Partial game-title browse search | `game_browse_partial_search` (real browse source and cursor path: the full `Elden R` query is empty, the broader `Elden` stream contains160 candidates split equally between matching and unrelated names. Three24-card pages must return72 distinct matching games in source order, crossing a raw100-candidate boundary without repeating the original probe. This added workload is post-change evidence rather than a historical before/after case.) |
| Cached Browse viewer-state refresh | `viewer_context` |
| Automatic empty-search expansion | `auto_combined_empty`, `auto_combined_established`, `auto_separate_empty`, `auto_browse_empty` |

Repeat `--case` for several cases. Group selectors are alternatives: `--filters-only`, `--contributors-only`, `--edge-cases-only`, `--stress-only`. Read the case list before combining a selector with `--case`, because named cases must belong to that selection.

Cold portfolio examples (use equivalent fixtures and a trusted pre-change commit):

```powershell
.venv/Scripts/python.exe scripts/benchmark_search.py --case game_person_cold --case game_company_cold --provider-delay-ms 750 --baseline-ref BASELINE_SHA --output .local-design/search-browse/portfolio-before.json
.venv/Scripts/python.exe scripts/benchmark_search.py --case game_person_cold --case game_company_cold --provider-delay-ms 750 --output .local-design/search-browse/portfolio-after.json
```

Repeat at the default 50ms provider delay and run `game_person_cached`/`game_company_cached` separately for warm regressions. Baseline replay includes the game browse transport, title candidate acquisition and person discovery modules; it still uses current routes, response models and fixtures. The cold fixture creates the separate mapping-reference metadata tables before timing, in addition to the normal statistics fixture tables. Person cross-domain identity checks are marked fresh after source acquisition to isolate credit loading, as in the cached fixtures; this is not a person-identity benchmark. Preserve unknown/outage behavior with the discovery-source, portfolio PostgreSQL and query-batching tests; the successful all-title-match fixture does not establish ambiguity handling or real provider health.

November 2026 cold-portfolio comparison against `3c4c8286`, on local PostgreSQL with the same 60-work fixture:

| Person portfolio measurement | Before | After |
|---|---:|---:|
| Complete acquisition, 50ms providers | 16.13s | 11.16s |
| First usable four works, 750ms providers | 9.45s | 4.87s |
| Complete acquisition, 750ms providers | 113.61s | 46.41s |
| Physical provider requests | 138 | 50 |
| Source-index page writes | 34 | 2 |
| SQL reads / writes, including pagination validation | 1,686 / 995 | 1,686 / 947 |

All 60 paginated work titles/roles/order had the same fingerprint and the same 22,294-byte aggregate public response. Controlled company ingestion stayed approximately 3.2s with 750ms pages, three source-page calls, unchanged membership and SQL cost. Cached person/company routes retained their existing 10/9 reads with no provider requests. Do not interpret the company's roughly 0.1s fluctuation at 50ms as an optimization or regression: its controlled source pages bypass the changed IGDB field projection.

Remaining local work includes ingestion/binding and replaying full cached person rows for successive mapping projections; the follow-up profile below separates this from provider-bound acquisition. Profile that cost on the actual VPS before adding a new index/cache or weakening identity checks. The measurements exclude worker idle pauses, optional person identity resolution, browser polling and real upstream responses; they cannot promise a universal load time. A local authenticated delayed-publication browser check showed 24 cards arriving automatically, all 30 accessible through pagination, completed works settling independently of identity enrichment, working mobile compact/timeline layouts, and preserved nonzero reload/back positions. Live IMDb acquisition alone returned Will de Renzy-Martin's 59 game titles in about four seconds; local IGDB credentials and authenticated beta cold-state verification were unavailable.

For batching investigations, `stages_ms` separates source acquisition/matching, canonical ingestion, binding publication and person-credit reprojection. These are wall times around the real methods, not CPU samples, and exclude the remaining admission/status/HTTP composition work. `igdb_logical_queries` counts the individual query scopes; `igdb_batch_width:N` counts physical IGDB requests containing N scopes. Unchanged logical-query counts and complete portfolio fingerprints distinguish better scheduling from less verification. Baseline replay includes `game_candidate_queries` when present in that revision; older revisions without it retain their earlier non-batching source path.

The follow-up profile against `6e6c8076` found acquisition/matching took 38.13s of a 45.53s cold run with 750ms providers; ingestion, binding and reprojection each took approximately one second. All 120 logical IGDB queries were split into 32 requests (mostly widths two and six) because durable cache misses reached the collector at different times. A bounded 10ms collection window reduced this to 17 IGDB requests (35 total provider requests, down from 50), with 35.27s completion and 27.23s acquisition/matching. First works stayed approximately 4.7s. At 50ms providers completion was approximately unchanged (10.41s versus 10.30s); this targets network-bound cold loading, not a CPU/SQL optimization. SQL reads/writes remained 1,686/947, all 60 paginated titles/roles/order and aggregate payload were identical, and the warm read remained provider/write-free. Four-title acquisition and newest-year-first traversal remain intact. Do not infer that a larger title budget is faster from a homogeneous exact-match fixture: compare difficult aliases, provider cooldowns and first-publication delays before changing it.

The bounded-pipeline follow-up against `deb74819` separates competing jobs from a single career. With 750ms HTTP, two distinct careers completed in approximately 10.9s versus 12.6s serially; the slower initial publication improved from 5.1s to approximately 3.9s. Both keep 48 logical IGDB queries and the same final participation fingerprint. The shared-career case exposed a regression at the old 10ms collection window (nine provider calls versus seven serially); 25ms coalesced the competing cache subscribers into three eight-query IGDB calls, six provider calls total. Completion returned to approximately 7s versus 7.2s serially, while both initial publications arrived around 2.6s instead of the second person waiting 5.1s. Shared careers do more local writes (about 240 versus 202) because each person publishes three verified prefixes instead of one person catching up through already-bound games; do not call that work eliminated. Provider lanes still have concurrency one. The 60-work single-person check retained the same final fingerprint, payload, reads/writes (1,686/947), and first publication around 1.2s; total 50ms-provider samples were approximately 10.2–10.7s. Do not promise faster isolated-career throughput from a concurrency change.

```powershell
.venv/Scripts/python.exe scripts/benchmark_search.py --case game_people_pipeline --provider-delay-ms 750 --baseline-ref deb74819 --output .local-design/search-browse/pipeline-before.json
.venv/Scripts/python.exe scripts/benchmark_search.py --case game_people_pipeline --provider-delay-ms 750 --output .local-design/search-browse/pipeline-after.json
# Repeat individually with game_people_pipeline_shared; also check game_person_cold.
```

The `auto_*` cases model the frontend's curated-then-broader HTTP sequence against real ASGI routes. Empty workloads use a low-popularity, zero-vote exact title; `auto_combined_established` uses a low-popularity movie with 10,000 votes and an empty series scope, so the movie must prevent both retries. Combined mode expands only when both title scopes are empty; separate mode expands only its empty scope. Browse retains explicit genre/score filters. `fallback_requests` counts broader retries; title discovery should reuse provider responses. These cases measure backend cost, not rendering or browser cancellation, which require frontend/UI verification.

```powershell
# Focused change: same cases and provider delay in both arms.
# Replace BASELINE_SHA with a trusted local pre-change commit SHA.
.venv/Scripts/python.exe scripts/benchmark_search.py --case movie_exact --case movie_cinema --baseline-ref BASELINE_SHA --output .local-design/search-browse/before.json
.venv/Scripts/python.exe scripts/benchmark_search.py --case movie_exact --case movie_cinema --output .local-design/search-browse/after.json

# Broad cross-category risk: omit selectors for the full matrix.
.venv/Scripts/python.exe scripts/benchmark_search.py --output .local-design/search-browse/full-after.json

# Large credits and catalogue; include mixed actor/crew to catch role-cache misses.
.venv/Scripts/python.exe scripts/benchmark_search.py --case people_combined --case all_contributors --local-titles 10000 --credit-works 5000 --output .local-design/search-browse/large-credits.json
.venv/Scripts/python.exe scripts/benchmark_search.py --stress-only --local-titles 10000 --credit-works 5000 --output .local-design/search-browse/stress.json

# Only when investigating eligibility cost versus result quality.
.venv/Scripts/python.exe scripts/benchmark_search.py --contributors-only --skip-contributor-relevance --output .local-design/search-browse/relevance-bypassed.json
```

`--baseline-ref` executes selected trusted local core modules inside the benchmark process, without changing the checkout. It does **not** restore routes/models/frontend/fixtures. If those changed, compare isolated checkouts or equivalent fixtures instead; do not label this option a complete historical application replay. A baseline run must not discard unrelated working changes.

For frontend loading/view changes, use these backend cases where relevant and verify actual tab/sort/grid/timeline transitions, stale responses and viewport refill in the real page. ASGI measurements cannot establish UI stability.

Combined contributor search uses the shared Games source cache progressively: cold name discovery gets a 50ms wait budget per parallel domain branch, then returns pending evidence while the existing source flight continues. Saved Games and movie/series matches remain eligible for immediate composition; direct Games-only search retains its complete-discovery read. The `people_combined` case covers composition cost, while the focused progressive people/company PostgreSQL tests hold providers open to verify early pending responses and one shared admission. Deferred provider/SQL work can outlive a response and must not be mistaken for eliminated work in per-request counters. Optional portrait-batch POSTs do not invalidate browser navigation or result caches; tracking writes still do.
`series_sections` exercises the complete default series shelves. `series_sections_stream` and `movie_sections_stream` exercise the progressive browser response: each named shelf arrives independently in its original slot; Newest may return six eligible events before the full chronological selection finishes. Preview membership may differ from the finalized six and is intentionally stable in the mounted page. Timelines and View all await the complete window and retain their existing event/cursor semantics. Equivalent shelf/route defaults share that selection; previews never become paginated snapshots.

The screen background worker samples ten entries from each of the four public
default shelves per media type. It reads completed Newest selections and cached
MDBList rankings, including snapshots written by API readers. Cold rankings use
local rows and await Browse's normal publication of provider results. The
worker skips tracked titles by native ID or verified catalogue links and reuses
durable title and season snapshots. It reads a small round-robin shortlist from
existing filmography evidence. The interactive shelves and actor pages gain no
worker I/O. Pair the shelf and actor benchmarks with `test_screen_highlights_pg`
and `test_read_workers` for warm reuse, cached credit repair, deduplication, and
foreground admission while a background request is pending or in flight.

Run both normal 50ms providers and `--provider-delay-ms 750` when investigating cold loads. `shelf:N:ready_ms` measures server iterator readiness, not browser paint or network flushing. Stream `ms`/provider counters cover the foreground response; `complete_ms` and `complete_provider_requests` drain and account for the retained public continuation before the next sample. Cached MDBList feed fixtures do not establish genuinely cold ranking acquisition latency. Compare full-window identities, payload and SQL against the non-streaming baseline; early previews are a deliberate behavior change. Progressive responses attach fresh private context per delivered shelf (currently six more compact SQL reads than composing all four at once). Automatic idle prefetch of the other media type is removed.

Chronological discovery and lightweight title evidence use two-hour TMDB response caches; finalized chronological selections use four-hour memory and disk freshness. Other TMDB consumers retain their own TTLs. Completed preview-owned selections also use an atomic, bounded disk cache (64 selections, at most 2 MB each). Fresh public selections are shared across clients/viewers with equivalent effective filters; provider credentials scope in-flight authentication failures, not completed public evidence. Fresh disk selections survive restarts; shelves can serve selections up to six hours old while one bounded continuation refreshes them. Timelines wait for fresh evidence. Partial acquisition failures do not replace durable selections. The first six checks overlap the remaining discovery pages, preserving the same complete candidate pool and final duplicate-summary precedence. The benchmark isolates and clears disk snapshots outside measurement; restart, expiry and failure behavior belongs in focused tests. The progressive PostgreSQL tests also exercise a second HTTP client/viewer with a different provider key and a cleared memory cache: zero repeated metadata calls, fresh private tracking state. Games retains its existing two-hour public pages and four-to-six-hour ranked/catalogue source caches; its progressive PostgreSQL tests cover shared work across session factories. Country, effective policy, visibility, event options and date window scope selection identities. Never share composed viewer/editor state as public metadata. Distinguish controlled provider timings, production endpoint latency and browser image/decode time.

Movie/series detail Information and missing primary copy reconcile through the existing `/title/{id}/people` response. Its compact public `primary` projection reuses normalized catalogue attributes and specific snapshot JSON fields; it carries no editor/progress/artwork state. Initial title reads use the same cached projection without provider I/O. Unknown facts show skeletons only while primary acquisition is pending; successful empty or unavailable results settle them. Failed/deferred primary repair keeps retry ownership even when cast is usable. `test_media_credits_pg` covers cold movie/series repair, warm reuse and private-state exclusion; frontend detail-data/people-loading tests cover known-empty and retry semantics. Verify the actual detail page at desktop/mobile with delayed metadata: both Information layouts must fill without reload and selected artwork/editor state must remain owned by their existing controllers. This adds one focused snapshot read per title/people projection, rather than another provider request or a full-page refresh.

## Compare equivalent profiles and stages

Cached game-person fixtures carry the current credit policy version. Legacy policy reprojection is a separate correctness path; it must not be mistaken for a warm source cache hit.
Baseline replay includes the game contributor works projection; response models, routes and database fixtures still use the current checkout.

The harness runs three profiles automatically:

- `curated`: votes 250 OR popularity 25, movie runtime 30, documentary exclusion.
- `floor_disabled`: popularity 0, votes 250; runtime/category restrictions remain.
- `show_all`: personal popularity/runtime/category curation bypassed; explicit filters remain. Quick-search contributors use permissive preferences for this comparison, not a product Show all control.

`--skip-contributor-relevance` separately bypasses bounded contributor work eligibility **for the benchmark only**. It changes result quality and does not disable acquisition limits or add an account setting. Use it for explicit relevance-cost investigations, not as the normal performance target. Popularity-off and eligibility-off are different controls.

Use `--stage-timings` for contributor discovery, local candidates, viewer policy,
people/studio evidence, local eligibility, policy scans, worker acquisition,
Games branches and ranking. These are inclusive wall-clock durations; nested
stages and overlapping branches must not be added together. Worker provider
durations are summed across jobs and can exceed the enclosing wall time.
`evidence_credit_rows` counts cast/crew/work records returned to Python by the
evidence reader, including request-owned payloads; it is not a network byte count.
Warm header/summary hits return zero credit rows.

`--concurrent-readers 8` runs each contributor operation concurrently for eight
distinct database users with equivalent policies. Use explicit `actor`, `crew`,
`studio`, `negative_studio`, `people_combined` or `all_contributors` cases. The
harness checks identical result composition between readers, reports per-wave
wall time plus `reader_p50_ms` and `reader_max_ms`, and aggregates SQL/provider
work across the wave. Response fingerprints/bytes describe one equivalent
response. Each profile updates every reader's settings before timing. This
measures contention and shared public evidence, not different-policy privacy;
pair it with the concurrent-viewer policy test in `test_contributor_evidence_pg`.
Authentication remains stubbed, and provider transport delay is controlled.

```powershell
.venv/Scripts/python.exe scripts/benchmark_search.py --case people_combined --case all_contributors --case studio --case negative_studio --credit-works 5000 --rounds 7 --stage-timings --concurrent-readers 8 --output .local-design/search-browse/contributors-concurrent.json
```

Each case resets relevant in-process caches; contributor cases also reset durable evidence. `cold` records initial discovery/admission. By default, `verification_worker` forces queued work due and includes the next result poll. Studio workers continue unresolved checks immediately and park positive samples; a later viewer without a qualifying witness can admit the retained second pages. Scheduled waiting is skipped. `warm` repeats reuse fresh evidence, including parked partial positive samples. `expired` forces durable expiry to check refresh admission. Inspect pending/row counts; cold contributors may intentionally be incomplete.

For cold screen-contributor measurements use `--verification-scheduler`. It runs
the actual scheduler against the disposable session factory, retains normal
continuation/idle waits, and observes API results every 200ms. Add `cold.ms` and
`verification_worker.ms` for the measured discovery-to-settled journey.
`first_actor_ms`, `first_staff_ms` and `first_studio_ms` start after the initial
response and measure the first nonempty observation, not a browser paint or the
completion of every contributor. SQL counts include these observations and vary
with duration. In concurrent runs, readers may legitimately straddle a commit;
the final quiescent wave must have identical results for equivalent policies.

`--provider-jitter-ms 150` adds deterministic 0/150/300/450ms per-candidate
variation on top of `--provider-delay-ms`; both arms use the same IDs and delays.
`--active-search-demand` sends a stable search ID with increasing generations
through the real per-viewer admission/renewal path. Use it with
`--concurrent-readers 8` to exercise demand rather than only shared evidence.
The worker's total remains four concurrent provider requests: four people, two
initial studios, or a fitting prefix of mixed jobs. A fresh studio continuation
costs only its remaining movie/series pages. Pair concurrency benchmarks with
the distinct-policy, competing-viewer fairness and lease regressions.

`--studio-fixture CAPTURE.json --studio-query Marvel --case studio` replays public
studio evidence instead of the synthetic studio payloads. The capture contains
`cases`, each with `term` and up to eight `candidates`; each candidate supplies
`native`, `name`, `image`, `first` and `full`. Evidence contains `works` and `pages`
(`movie`/`series`, next page number or null). Full evidence retains first-page
rows followed by second-page rows within each media kind. Only public evidence
belongs in a capture; keep raw captures in a verified ignored directory. This
replay controls provider delay and does not establish live-provider latency.
`provider_payload_bytes` counts uncompressed JSON from controlled TMDB responses,
not actual compressed HTTP traffic. Public response bytes remain separate.

## What the output establishes

- JSON records `ms`, `db_ms`, read/write statement counts, SQL signatures (`sql_patterns` plus `sql:...` counts), provider endpoint counts, result identities, row counts, pagination and pending state. Missing counters mean zero.
- The harness also records response `payload_bytes` and `total`. Game list identities exclude fixture insertion timestamps and the newly projected year/genres; dedicated API tests verify those descriptive fields. Game cases seed `local_titles` actual game entries across five statuses, two genres and 26 release years. Their list membership/order/progress fingerprint remains comparable while response metadata grows. They do not establish expansion constraint behavior or UI performance; use the game PostgreSQL and browser checks for those.
- Explicit game-favorite cases also seed ordered favorites for those works; their fingerprints omit insertion timestamps and descriptive year/genre fields, matching list comparisons. Explicit game-activity cases seed fixed-time, verified public status-change windows; legacy unverified rows, privacy exclusions, exact achievement evidence and note-only writes are tested separately in PostgreSQL. Avoid interpreting a benchmark seeded by a new case as historical before/after evidence for a route that did not previously exist.
- Compare matching case/profile/stage. Compare result fingerprints and flags for optimizations; document deliberate relevance/behavior changes separately. A fingerprint covers returned content/order, not whether a synthetic fixture represents user intent well.
- Compare SQL counts **and payload cost**. Large-credit stress exposed roughly 400 ms of repeated DB transfer with just four reads. Query-count parity alone does not establish performance parity.
- Healthy warm cases should reuse provider evidence. The forced-outage fixture can still record one immediate failing provider invocation per poll; failures are not cached as successful empty results. Negative studios should stay omitted without repeating provider discovery until expiry.
- Worker counters include harness queue probes and forced-clock writes. When reporting production worker SQL costs, identify and exclude only verified harness-control operations. Current examples are `WHERE ...next_attempt_at IS NOT NULL` probes and clock-advancement updates. Check the current callers before subtracting counts: matching a SQL pattern alone is not proof that an operation is artificial. Retain real lease/settings/evidence operations; explicit instrumentation labels are preferable if this evolves. State whether final-poll work is included.
- Default provider misses simulate 50 ms; auth is stubbed and MDBList feed retrieval is mocked. HTTP counts cover TMDB misses. Cold does not flush PostgreSQL's buffer cache or necessarily reconnect HTTP. `db_ms` includes driver transfer; it is not PostgreSQL CPU time.
- `details_then_timeline` includes priming 20 detail requests. `sparse_viewport` aggregates up to six refill requests. Do not present either as a single ordinary API call.
- One cold sample and three warm samples are diagnostic, not production percentiles. Use repeated comparable arms for small latency claims. Browser debounce/network/rendering and concurrent VPS load are excluded. Initial real connectivity retries may exceed the immediate-failure fixture's timing.

## Correctness tests and self-maintenance

Select neighboring `unittest` modules rather than adding tests that mirror implementation. Relevant suites include `test_browse`, `test_discovery_policy`, `test_tmdb`, `test_result_filters`, `test_contributor_evidence`, `test_contributor_evidence_pg`, `test_contributor_search`, and `test_studio_discovery` under `backend/tests/`. Database suites require their explicit disposable DB variables; do not count skipped DB tests as successful database verification. UI changes also use neighboring `node:test` coverage and real-page checks as appropriate.

When modifying the harness, preserve profile distinctions, cache reset/expiry behavior, SQL/provider instrumentation, realistic data volume and result-quality checks. Extend case coverage for new result features when existing cases do not exercise them. Run the changed cases and relevant regression paths, then update this reference and the skill's architecture guidance if their claims changed. Do not store machine-specific timing thresholds as universal pass/fail requirements.

## Improving the implementation or benchmark

`game_portraits` is separate from `game_credits`: the latter measures the existing complete projection without initiating portrait retrieval. Run `--case game_portraits --local-titles 100` for acquisition/cache cost and the same command with `--baseline-ref <task-start-sha>` to replay the original portrait module. That baseline intentionally returns all IMDb portraits; current behavior returns four TMDB and four IMDb portraits, with the same eight person identities/order. The fixture measures eight TMDB requests plus one IMDb batch when cold, zero provider calls when warm, and counts lease/settings/cache SQL as real work. It does not measure provider failures, actual browser paint or the upstream rate limiter; focused person portrait/source tests cover bounded concurrency, retry evidence and editing/cancellation races. Keep those semantics explicit when comparing latency: prioritizing TMDB intentionally adds cold requests compared with IMDb-only batching. Source caches are public provider evidence, while both portrait types remain behind Games access; a portrait-only find result never merges public person identities.

`game_details_cold` measures the catalogue details route with primary IGDB and optional character acquisition each delayed by `--provider-delay-ms`. Run it separately, for example `--case game_details_cold --provider-delay-ms 2000 --rounds 3`. Compare an otherwise identical arm with `--primary-blocking-reference`, which restores the former 15-second initial wait; this is a controlled blocking-reference comparison, not a full historical checkout replay. Each cold profile reacquires the fixture snapshot. The initial progressive response intentionally lacks primary content; compare its cost separately from `primary_ready_ms`, public primary projection size, and complete-journey SQL/provider/write counters. The latter waits for optional source work too. Verify canonical identity and exclusion of private entry/notes and credit payloads from the primary delta. Backend ready-event timing excludes browser polling, network, decoding and rendering; it is not LCP. Warm `game_metadata` fixtures carry current release/artwork policy versions so a warm-header case does not silently measure an upgrade.

`game_person_roles` measures the approved status route with 100 displayed work IDs. It checks exact work membership, character evidence, no provider work/writes, and no raw source payload. The batch is a request bound, not a stored/displayed collection limit: the browser publishes further mounted cards sequentially in batches on a public revision change. Cached person fixtures carry the current person-connection version; legacy version refresh is tested separately in disposable person integration tests. Do not describe these cached/header cases as a cold provider acquisition benchmark.

`game_title_mapping` exercises the shared public IGDB candidate cache, both search/exact query branches (ordinary games requests for search, compatible filter-only multiqueries), complete retrieval evidence and exact accepted identity. Cold profiles remove only their candidate snapshot; warm samples reuse it. Explicit Wikidata discovery is controlled as unmapped, so its timing is not live SPARQL or full person acquisition latency. Provider requests use the configured delay. Candidate changes also perform targeted evidence invalidation; count that SQL alongside cache reads/writes. Cached person fixtures carry the current discovery matcher version so legacy upgrade admission is not mistaken for a warm lookup.

`game_title_mapping_deep` uses an undated title with independent Steam character/studio corroboration and direct IMDb cast evidence. Cold profiles remove its candidate/support snapshots; warm reads reuse them. It asserts the exact game and corroboration tier. All provider calls are controlled and delayed; neither this nor the fast case measures real Steam/IMDb latency. The existing fast case must retain its provider/SQL profile when deeper matching is added. Metadata fixtures carry the current release policy so warm headers do not accidentally benchmark a policy upgrade.

Unknown-title deferral keeps persistent identity gaps for 30 days and stops immediate transient retries after three attempts (then daily admission may retry). Changed source titles or matching public evidence release the cooldown. These remain unknown results, never exclusions. `test_game_imdb_discovery_pg` covers daily reuse, targeted release and bounded retries; `test_game_imdb_discovery_source` covers skipping corroboration that cannot break exact independent-title ties. Candidate retrieval keeps identity facts and the primary cover but leaves descriptions and optional galleries to detail enrichment. The two mapping benchmarks do not simulate large galleries or repeated unknown titles, so use those focused checks for the intended savings. Changed candidate/support publication also performs a targeted UPDATE to release affected unknown cooldowns; count these cold writes even when no row matches. Warm cache reads require no such writes.

The case names, fixture sizes, profiles and current mechanisms above describe the harness, not limits on future improvements. Existing checks are a starting point: add or replace instrumentation, fixtures and comparisons when they better represent the changed path, while retaining meaningful quality, scale and failure coverage. If the workload changes, run comparable arms or document the break in comparability. Do not force a better design to reproduce obsolete query counts, payload shapes, cache layers or provider budgets. More work in one counter can be justified by lower overall latency/resource cost; explain the tradeoff.

`game_browse_most_played_preview` and `game_browse_most_played_grid` exercise the Steam chart and IGDB external-game mapping with 100 ranked entries. The six-card shelf resolves the first six raw positions, continuing into the remainder for exclusions, unresolved identities or duplicates. The full grid reuses an available prefix and resolves the remainder; a direct cold grid retains one full mapping request. Continuations retain the original chart. Public source/page caches share work across viewers. Compare `steam_candidates`, provider calls, SQL and result fingerprints; fixed per-request fixture delay does not measure upstream payload-dependent latency. Source/cursor tests cover excluded candidates and later chart changes; durable cache tests cover concurrent and independent warm readers.

Browse/profile tab intent warming includes Movies/Series statistics, approved Games statistics/lists and Games Browse. Bounded private navigation snapshots remain viewer-scoped; Games snapshots reuse middleware-provided account approval for the current viewer; other profiles still require a fresh profile-header visibility check, and denied accounts fall back to normal server navigation. Backend Games APIs continue enforcing admin approval. Games Browse snapshots preserve completed shelves and form values; work details and contributor Games pages still require their normal full navigation. Existing `game_list`, `game_statistics_overview` and `game_browse_preview` cases guard endpoint identity/SQL/provider/payload behavior; they exclude navigation prefetch, permission checks, image cache and chart startup. Measure repeat tab switches and denied cached navigation in the authenticated browser separately.

Favorites displays approved Games below the existing Movie/Series groups, retaining independent domain ordering and the 50-game page. The two reads run together after profile policy is known; one unavailable domain must not hide the other. Mixed IDs remain namespaced in browser reorder state, and only changed domains are persisted. Cached mixed Favorites also recheck profile visibility before reuse. `game_favorites` and `game_favorites_page_two` guard Games endpoint SQL/provider/payload/identity behavior; actual-page checks cover combined display, overlapping numeric IDs, reorder/cancel, removal and the domain-specific write bodies.

Browse now owns a three-panel mounted tab shell. Each panel retains filters, pagination, card DOM and decoded posters. Hover/focus warms one shared load for the intended tab (respecting saving/slow-network preferences), including at most six primary images; revisits show the retained panel synchronously. Inactive panels cannot change the URL or advance pagination. Stable IDs are scoped per panel, and all controllers/observers are aborted on full Astro navigation. Tab switches replace the current history state without taking over reload/history scroll restoration. After a minute, activation may recheck private card state without replacing results or fetching posters; pending editor writes take precedence. Server movie/series search and Games browse benchmarks guard endpoint work, but do not establish mounted-switch latency: verify real node/image identities, separate filters, mobile controls, rapid switching, cancellation and zero-demand repeated switches in the authenticated browser.

Game primary publication also carries source links and public platform releases. This adds three focused reads to a changed primary publication (source URL projections, Steam identities and platform release rows), with no extra provider requests or warm initial-page reads. Release rows retain IGDB status and precision: beta/early-access events must not become full-release dates. Test replaced release IDs, partial dates, destination labels and in-place publication separately; the cold benchmark fixture has no platform release rows.


### Staged mapping / early-publication check (November 2026)

Compare both the original fast reference `fcee30a7` and the working transport/regression reference `8085c4c3`. The original successful fixture accepts search batches that live IGDB rejected, so its timings are an optimistic reference rather than a working live baseline. Preserve positive matching coverage: exact-first can stop at a terminal ambiguity, while a single exact hit must still obtain search evidence.

Fresh controlled 750ms-provider measurements on the same isolated PostgreSQL/VPS environment:

| Measurement | Original reference | Regression reference | Staged mapping |
|---|---:|---:|---:|
| Two distinct careers complete | 10.75s | 32.59s | 24.50s |
| Two overlapping careers complete | 6.47s | 19.09s | 15.15s |
| Slower distinct person's first four works | 3.76s | 11.63s | 9.25s |
| Single 60-work career complete | 32.92s | 55.50s | 55.18s |

The staged column is the median of two current samples; each reference was refreshed once and agrees with the earlier repeated baseline records. All complete-portfolio fingerprints and ASGI payload sizes matched. Pipeline concurrency stayed one per provider lane. The all-unresolved 60-work fixture still needs 120 logical IGDB queries / 94 provider requests: early exit must not be presented as universally reducing that work. Identical-query probes reduced physical calls 3 to 2; terminal-tie probes reduced 4 to 1 without certifying a positive or complete scope. One competing sample fragmented a filter batch, yielding 37 rather than 36 provider calls; the other used 36. Do not hide that variability.

Earlier publication has a local cost: cold-person SQL grows from 1,686 reads / 1,007 writes at the working reference to approximately 1,724–1,734 reads / 1,026–1,031 write statements. Distinct-pipeline write statements grow 456 to approximately 517, while total observed reads fall with the shorter run. These include provider accounting and projector/observation work; pipeline reads are not per-route production budgets. Warm people/studio routes retain 10 / 9 reads, zero provider calls/writes and unchanged payloads. Compare equal card-count milestones: the first staged publication may contain fewer than the former four-card batch. Raw reports and intermediate samples belong in an ignored runtime directory.


### IGDB request overlap validation

The `44abb797` staged reference serialized IGDB HTTP. Compare it with the bounded two-request lane using `game_people_pipeline` and `game_people_pipeline_shared` at 750ms as well as cached people/studio controls. Count the extra advisory-slot reads and provider-start writes; verify complete portfolio fingerprints and equal-size publication milestones. The 60-work cold fixture controls the acquisition source and does not exercise the HTTP lane, so it is a control rather than evidence of this overlap's benefit. Keep historical timings above labeled with their original single-request lane.

Live diagnostic examples use Control Resonant, Alan Wake II and Quantum Break with the existing identity fields and separate exact/alias and search branches. Their three exact filters fit one multiquery, while the three search commands remain ordinary games requests. Compare branch identity sets and payload sizes, request starts, simultaneous requests and complete elapsed time; do not confuse a failed search-containing aggregate (`[]`) with a successful empty named branch (`[{"name":"q0","result":[]}]`). Report live small-sample timing separately from controlled portfolio/database timing.

Fresh validation of the two-request lane used26 invocations/74 raw sample records on the same isolated VPS/PostgreSQL environment. Current750ms pipeline values are medians of two samples; each reference was refreshed once.

|750ms controlled HTTP|Original optimistic fixture|Working regression|Staged reference|Two-request lane|
|---|---:|---:|---:|---:|
|Distinct careers|10.76s|32.55s|24.86s|17.04s|
|Overlapping careers|8.48s|19.12s|15.11s|11.60s|

All complete identities/payloads match. Distinct-case provider calls were37 at the staged reference (one fragmented filter batch),36 in both current samples and36 at the working regression; overlapping cases retained18. Logical queries remain48/24. Slot admission adds reads, while shorter polling reduced total750ms reads from3,453 to about2,583 (distinct) and2,258 to about1,862 (overlapping). Four-work milestones improved9.58s→6.48s and5.23s→4.03s. Other providers remained concurrency1; IGDB reached2. The refreshed original shared fixture fragmented to8 calls/8.48s; its earlier best was6 calls/6.47s, still based on unsupported live search batching.

50ms distinct completion was9.34s→9.31s. Repeated overlapping samples had medians5.33s→5.41s; one current sample split four filters into two two-filter calls (19 total calls/5.67s), while both repeats used18 (5.30/5.41s). Keep that sample; do not claim universally unchanged call counts or zero low-latency overhead. The60-work controls remained about10.3–10.5s at50ms and55.2s at750ms with94 calls; their mocked acquisition bypasses the changed HTTP lane. Warm people/studio controls retained10/9 reads, zero calls/writes, identical10,297/9,689-byte payloads and comparable122.84→125.23ms /87.40→89.18ms timings. These are small controlled samples, not authenticated page timings.


### Live cold Ilkka verification (November 2026)

Three fresh local Windows/PostgreSQL 16.15 schemas exercised the actual actor ASGI endpoint, person/discovery services, normal job cadence and real provider responses for IMDb nm1456184. No source snapshots/mapping index were copied; unrelated standard fixture users/movie data remained. The two current samples retrieved the source connection in 4.06s / 3.45s, showed first works at 10.00s / 10.06s and all 8 works at 16.08s / 16.09s. A current-code reference restoring the former serial HTTP lock showed first works at 9.45s and all 8 at 16.09s. This is a serial-lane comparison, not a historical application replay. Do not claim a measured full cold Ilkka improvement from the controlled competing-career percentages above.

All three runs retrieved 105 credits, found 13 source games, verified all 13 mappings and returned identical 8-card membership/order, roles, characters and posters. Child/expansion participation grouping accounts for the reduced card count. Each run made 23 actual HTTP calls: 3 IMDb, 8 Wikidata, 9 IGDB, 2 TMDB and 1 Twitch token. All returned 200, with no saved job/title errors or provider-operation errors. Warm actor reads took 23.24ms / 27.93ms and made zero HTTP calls. Full-list visibility and background-job completion differ: jobs completed at 16.08–17.73s, after the last visible card in two samples.

These are backend-ready API timings at 0.5s polling, excluding browser rendering/image decoding, database setup and an invalid first diagnostic attempt caused by an HTTP-observer argument-name error. Each valid run used a corrected observer, fresh Python process and isolated schema. Upstream/CDN caches may be warm while application caches are cold. Keep the distinction between real response correctness, local backend latency, simulated pipeline measurements and actual page paint. No production implementation change resulted from this verification.


### Child-record effort audit

Real IGDB classification of Ilkka's 13 source games: 6 main games, 1 remaster, 1 standalone expansion, 3 ordinary expansions, 2 DLCs; no ports/updates. Actor works fold ordinary expansion/DLC participation into parents; studio/staff expansion pages remain eligible. Six fresh local real-provider audit arms kept 8 visible cards. Known-child omission was an audit-only counterfactual, not production exclusion/deferral: omitting the 3 ordinary expansions kept 23 HTTP calls; omitting 2 DLCs reduced 23→20 by avoiding one two-filter candidate batch and two searches. Omitting all 5 children still used 20. IMDb source retrieval remains 3 requests / 105 credits. These records are 38.5% of title count, not 38.5% of latency; shared batches and overlapping requests prohibit that attribution.

Audit wall times ranged 15.90–21.93s amid Wikidata outliers up to 7.67s, so do not claim an end-to-end percentage speedup from those omission samples. An audit-only bulk explicit-reference prefetch retained all 13 mappings and identical 8-card output/roles/characters/posters while reducing23→15 calls (Wikidata 8→2, IGDB 9→7). Its 16.02s visibility did not establish improvement over earlier 16.1s real baselines; initial publication was delayed by its whole-group barrier. It demonstrates a request-saving opportunity, not a shipped optimized pipeline. One 1062 parent fetch still repeated metadata already present in the bulk 10-ID result because caching is query-keyed.

The current four-title acquisition cap gates cheap identity lookup as well as expensive matching. Prefer bounded bulk identity/classification and metadata reuse, then primary-first publication with child/port/update work pending for a background tail. Preserve child-only parent participation; do not infer type from title text or permanently discard source rows. Retain standalone expansions as independent works. Company acquisition likewise fetches all game metadata and version/port/expansion parents before filtering documents; its studio latency impact was inspected in code, not live-benchmarked here. No production policy or implementation changed during this audit.


### Primary-first works implementation: live regression cases

Compare pinned07dec09c against this change using fresh local PostgreSQL schemas and actual providers for Matthew Mercer (IMDb nm2233310), Activision Blizzard (IGDB179), and Activision (IGDB66). Read-only pre-baseline diagnosis found Blizzard's beta job already complete18 source records/noerror; a direct live source page finished1.99s. No endless hang was reproduced. The one-worker queue was then tested directly by starting66 before enqueueing179.

| Live case | Before all visible | After all visible | Works | HTTP before→after |
|---|---:|---:|---:|---:|
| Matthew Mercer |370.14s|221.28s|247|452→271|
| Activision |161.45s|107.69s|695|143→136|
| Activision Blizzard, alone |4.46s|4.43s|10|4→6|
| Blizzard queued behind Activision |10.68s|5.48s|10|14→13 combined traffic|

Mercer's discovery completion (including retry handling) was434.46→221.28s; visible-card population is the equal-membership comparison above. Source coverage was identical:295 game titles,269 mapped,10 verified exclusions,16 unresolved; actor-role source287. Activision received all1214 participation records in both arms; Blizzard18. All measured live HTTP responses were200; job-error lists were empty. Canonical IGDB membership, titles, years, release-date groups, roles and characters match. Exact equal-date tie order can differ because cold local insertion IDs differ; do not claim exact ordering equality across those ties. Warm reads made zero HTTP calls. Small-company isolated total latency is unchanged and its phased tail adds2 calls plus SQL; that cost is retained in the report, not hidden as universal call reduction.

The existing benchmark_search matrix covers60-work person/company cold at50/750ms, competing/shared careers at750ms, cached people/company, fast/deep title mapping; current50ms cold controls were repeated once in reverse order. All result fingerprints/payload sizes match; no matching thresholds or source limits were weakened. All-unresolved fixtures retain94 calls and roughly10.5s/55s completion; the studio fixture remains an ingestion control because its source is mocked. Report its small timing/SQL differences separately from the real-provider gains. Tests also cover deferred titles without false negatives, bounded fuzzy admission, parent metadata reuse, unknown game kinds, port-tail completion and a blocked company allowing another lease to finish. One pre-existing archived-title detail test fails identically on pinned before; the older annual-sports matcher-version assertion is excluded, neither counted passed.

### Provisional bulk portfolios (November 2026)

`game_bulk` is a separate initial display pass, followed by the existing participation verifier and then background primary metadata acquisition. It does not save provisional IMDb bindings or mark credits verified. Existing IGDB entities and private tracking are reused. Person candidates require an unambiguous normalized title/year root and positive non-mobile platform evidence; company candidates use explicit IGDB involvement and classification. Actor child participation folds into the base; staff/studio expansions remain independent. Unknown types/platforms and conflicting candidates are omitted from the initial batch.

A read-only execution of the new source module against live providers, without copying application mappings, returned Mercer238/253 in3.254s (0 false positives,15 false negatives), and Activision689/695 in1.008s (0 false positives,6 false negatives), against the saved beta baselines. These are whole source batches, not per-game times. The earlier Activision prototype returned690; the implementation additionally rejects IGDB Erotic theme42, excluding14558. Counts are reference-relative, not proof that every baseline classification is correct. The source acquisition has a3.85s deadline and may return fewer positives when providers are slow. These samples omit durable provider-cache/lease SQL, canonical publication, scheduler contention and browser polling, so they do not establish an end-to-end production latency guarantee. A separate local PostgreSQL control published690 synthetic compact candidates in0.214s cold and0.015s with existing identities; do not add different-environment timings and label the sum a live measurement.

Compatibility runs of the existing60-work cold cases at50/750ms retained identical full-portfolio fingerprints,94 person provider calls and3 company calls. The harness drains the existing verifier, not the new bulk scheduler. Person completion was11.815→12.905s at50ms and56.114→56.739s at750ms; company1.013→0.982s and3.110→3.087s. SQL reads/writes were1716/1022→1795/1037 and1730/1029→1803/1041 for people;285/315→290/316 and287/316→290/316 for companies. Retirement/header checks and final metadata admission add SQL. Warm reads add one small bulk-status header (9→10); person payload adds15 revision bytes (22294→22309), company payload stays20967bytes. These single controlled samples are compatibility/cost measurements, not evidence that full verification became faster.

Disposable PostgreSQL regressions cover identity reuse without private-state loss, separate provisional evidence, retirement/late negatives, bounded verification deferral, expired metadata requeue, interactive promotion and metadata admission after the final person projection. Production-built authenticated pages were exercised against a disposable synthetic backend: saved cards rendered first, delayed bulk cards appeared automatically, pagination loaded the remainder, rejection removed a card while a retained verified card stayed mounted, completion stopped the indicator, mobile compact layout had no horizontal overflow, and opening a provisional game loaded primary details. This is rendered reconciliation coverage, not live beta cold-load timing.

### Filtered source sharing and explicit voice jobs

IMDb's live person connection can place voice performances under `miscellaneous` while supplying an explicit `voice actor: character` job. Request Crew jobs and normalize only explicit voice-actor jobs or the dedicated dubbing category into acting participation. Preserve the raw category/jobs separately; the normalized category remains the person-credit source-key and stale-binding-retention identity. Other miscellaneous jobs, including facial motion capture and voice direction, retain their source role. Person component version3 and credit policy3 refresh old source projections once. Old unfiltered50-credit cursors restart rather than entering the filtered250-credit connection.

Bulk acquisition and person verification now share filtered250-credit IMDb pages through `game_person_source`, with a five-minute fresh-only durable cache and deployment-scoped coalescing. The shared loader owns its HTTP transport, so cancelling a bulk subscriber cannot close another subscriber's client. Normal full source/cursor validation remains; expired/error evidence cannot become a successful empty connection. Scheduling-only playable-name hints prioritize missing matches even without a year. A bounded optional article-after-colon slug variant retrieves names already accepted by the existing title-format rules; it changes retrieval, not verification thresholds.

Fresh live-provider runs seeded only beta's two existing public reviewed mappings: White Knight Chronicles II→IGDB7483 and Warframe: Tau→Warframe2903. They did not copy source caches, automatic mappings or person participation. The final run showed245 at2.861s,247 at4.999s,254 at8.737s and257 at25.013s. All253 original canonical IGDB works are present at the end, plus four additional explicit voice-actor works: Danganronpa Another Episode: Ultra Despair Girls, Sonic Forces, The Legend of Zelda: Tears of the Kingdom and Yakuza0: Director's Cut. Do not describe a253-count intermediate page as complete original membership. The empty-database comparison that omitted reviewed mappings could not establish whether beta's custom mappings worked. The two Like a Dragon actor gaps were missing job evidence, not failed identity mappings.

Both workers together made only2 person-source HTTP requests instead of the prior bulk2 plus normal13; the final run made6 total IMDb,17 IGDB,10 Wikidata and8 Steam requests before257 became visible. Other IMDb requests belong to matching/support. A prior variant without the optional subtitle slug took47.505s and39 IGDB calls; upstream timing/cache differences prevent attributing the entire delta to that one variant. All timings are single backend samples with shared provider lanes and durable publication, excluding browser paint and remaining accepted-title verification. Activision retained695 at4.649s in the earlier run of the same source-sharing/role change; the subtitle variant affects people only.

The existing60-work50ms compatibility harness retained fingerprints, payloads, warm reads10 and94/3 provider calls. Against the prior contended gap-fix sample, person16.957→12.051s, SQL1792/1034→1803/1039; company1.586→0.972s, SQL290/316 unchanged. The prior person sample fragmented into95 calls; both have120 logical IGDB queries. These are compatibility/resource checks, not a controlled isolated percentage speedup. Focused tests cover shared-page cancellation/reuse, old cursor reset, unknown-year scheduling hints, explicit/non-voice miscellaneous jobs, stale voice retention and reviewed main/update-parent projection.

### Work-only progress and character enrichment

The work heading uses `works_current`, a changing `works_total` candidate upper bound, and `works_pending`. Source IDs are role-specific public references, counted relationally in PostgreSQL against admitted/published sources and fresh outcome headers. Unknown/incomplete source coverage has no denominator. Already admitted validation does not hold the heading indicator open; background corrections still update mounted membership. Company header/variant acquisition distinguishes missing participation from its accepted-record tail. These counts cover the complete public portfolio, independently of mounted pagination and private list filters.

Character enrichment has its own pending field on work cards and compact caption responses. Pending IGDB details and the verified-credit-to-detail-admission handoff can show skeletons; completed `characters_complete` evidence, including verified empty, suppresses them. Ordinary source/identity/character polling can continue while the heading is idle. Loaded caption batches beyond100 continue while any batch is pending; pagination restarts its subscription. Counter motion respects reduced motion and navigation cancellation. The public work schema omits false character-pending fields.

Compared with the prior source-sharing60-work50ms sample, both final fingerprints and94/3 provider calls remain unchanged. Person12.051→12.381s, SQL1803/1039→1822/1039, warm reads10→11 and warm81.89→89.32ms. Company0.972→1.205s, SQL290/316 and warm reads10 unchanged. Person final pagination payload22309→24124bytes includes pending-character flags on60 cards and progress headers; company20967→21033bytes adds its work-stage header. The harness does not run bulk acquisition/detail workers, so it intentionally retains pending skeleton evidence. Page initialization reuses its existing count rather than repeating the public work-count query. These are single controlled backend samples, not page-paint or provider performance guarantees.

Rendered authenticated production-built pages against disposable PostgreSQL showed “Fetching2” while the denominator was unknown, then “Fetching34/36” with24 character skeletons. Completion/rejection hid the counter, spinner and skeletons, removed the rejected work and retained a verified card's DOM identity. A390px viewport had no horizontal overflow; reduced motion reported no counter animations. Focused tests cover accepted-validation separation, pending positive projection, exclusion-driven total changes, actual character jobs, completed-empty suppression and character-only poll completion. No production data is used by these tests.

### Episode publication and metadata wait follow-up (November 2026)

The 96-episode series_resolve case at 50ms controlled providers now uses 10 SQL writes instead of 393, with 30 rather than 29 reads and the same 13 provider calls. Cold complete acquisition across the three profiles was 0.91–1.09s before and 0.36–0.61s after; warm samples were 0.049–0.072s and 0.044–0.082s. Full episode fingerprints and payload boundaries remain unchanged. These are single-round local samples of background completion, not page-open or production percentiles. Bounded inserts and changed-row updates preserve canonical identities, recovered metadata and private watch facts. Disposable schemas include the existing production partial unique index so insertion races exercise real constraints; no application migration is needed.

Stale usable season catalogues return immediately, then a revision-qualified read joins the shared local refresh instead of adding a two-second polling gap. A controlled authenticated browser sample applied all 96 refreshed rows 50ms after server publication, with the next animation frame at 75ms. Cross-worker contention retains bounded polling; failures retain cooldowns. Game browser primary-status reads similarly join primary publication for up to 15 seconds, without extending initial HTML waits or waiting for optional characters. A gated PostgreSQL/API regression covers publication beyond the former two-second window. Cached progress and unsaved drafts remain independently usable.

### Game intent warming and VPS readiness (November 6, 2026)

Canonical game links and discover-game IGDB links now admit public metadata on the existing mouse/focus dwell and touch pointerdown. Client admission is bounded to one outstanding request and three distinct starts per visit, with offline/save-data/slow-network exclusions; server admission is approval-gated and limited to twelve requests per minute per client IP. Intent uses FINISH priority; direct demand promotes the same canonical job and provider subscribers. Navigation never installs cached game HTML or private editor state from intent. New work continues under existing shared flight/lease/concurrency limits after browser departure. Focus and touch admission were observed on beta; the PostgreSQL regression covers shared-flight click demand, one provider acquisition and rejection after access revocation.

Authenticated VPS beta measurements used existing public stubs without fetched IGDB snapshots, with live providers, no cache deletion and no network throttling. Times below include initial document TTFB and are relative to navigation start, not the later inline-script execution. Cover images can already be stored on otherwise cold metadata stubs. These are distinct-title samples, not paired causal speedup or percentile estimates.

| Game | Intent lead | Primary | Cover decoded | Backdrop decoded | Handlers ready | Cast |
|---|---:|---:|---:|---:|---:|---|
| Book of Unwritten Tales 2 (197) | none |4.018s|2.360s|not instrumented|2.570s|first rows4.920s|
| Breath of the Wild (203) | none |2.303s|1.433s|download complete2.564s; decode verified later|1.704s|first rows8.287s; full1041-source-credit completion verified later, exact completion not captured|
| Graveyard Keeper (202) | none |3.165s|1.422s|3.283s|1.706s|unmapped; no false complete/empty claim|
| Devil May Cry 5 (37105) |5.25s touch|1.182s|1.241s|1.241s|1.488s|complete219-source-credit response6.080s,37 people|

Risen 3 focus warming also returned204, with primary/cast rows at1.221s and cover decoded1.227s after navigation; its longer13-second lead is not a short-dwell comparison. Enabled controls were mounted before handlers; an actual quick-rating dialog interaction on203 completed by the next frame in9.1ms, without saving a rating. Full cast source counts are not visible actor counts. Portrait completion and optional store/achievement tails are separate from cast readiness.

A read-only100-sample VPS queue/publication probe around203 (roughly100ms sleep plus SQL execution per sample) observed zero queued game_provider_tickets; this bounds observed queue occupancy rather than proving zero sub-sample waits or separating all upstream HTTP time. Primary database publication preceded DOM primary application by approximately248ms. For37105, final cast publication preceded the complete response by approximately129ms. Existing primary-status reads waited580ms/1437ms for203/202 and applied data immediately afterward. Server clocks and browser wall clocks were used for cross-machine deltas; they are approximate. A warm203 DevTools reload trace measured LCP1.673s, TTFB1.091s and CLS0.00; this is a warm preview trace, not cold production performance.

Controlled disposable game_details_cold and game_metadata cases ran separately at750ms providers. Warm headers retain4 reads, zero provider calls and178-byte payloads, matching the prior warm control. Cold initial responses retain the progressive boundary; measured302–427ms. Combining those two synthetic cases in one harness invocation currently duplicates identity9000000, so do not use the failed combined run as a performance result.16 focused frontend tests, the new PostgreSQL sharing/access regression, Astro checks and build pass. No schema changes.

Next measured targets: initial document latency (1.0–2.0s in these preview samples), and complete cast acquisition/publication rather than the already-fast image transfer and controls. Longer-lived mapper primary readiness is complementary to intent; short touch lead cannot erase an entire cold provider journey. Per-provider service/queue timing below the sampler resolution and production percentile coverage remain future instrumentation work.

### Focus shared detail snapshots before JSON extraction (November 2026)

The shared detail artwork/source read and game-primary source read now materialize the entity/kind selection before JSON eligibility predicates. Preserve the original fields, ordering, excluded credit/review kinds and six eligible source slots; auxiliary jobs cannot displace older artwork. Migration mt083_snapshot_entity adds the entity lookup index and was verified applied on beta. The same helper serves games, movies, series and books; no private composed-response cache is introduced.

A paired live VPS probe before/after1ddfe507 retained identical complete response hashes and SQL counts across all four kinds. Full game detail composition203:974–1221ms→100–295ms (23 queries). Public work-details composition movie2:890–912→25–50ms (9); series1:895–906→29–35ms (9); book214:890–897→18–24ms (8). These are two observations per kind in a separate process using normal composition code, with a first-call preparation cost included; they are not browser paint times or percentiles. Browser authenticated full HTML fetches improved game2031258–1279→402–430ms and movie89881189–1420→259–544ms. A rendered game page retained ready primary metadata, eight preview cast rows, decoded/loaded cover and an enabled rating control.

Disposable game_credits at50ms providers retained identical fingerprints,52533-byte payloads,18 reads, the same1–2 write counts and zero provider calls. Small-fixture cold samples149/40/40→190/39/37ms and warm40/40/41→53/41/46ms include process preparation/noise; the fixture lacks the large unrelated snapshot corpus and does not establish a universal timing gain. The VPS measurements establish the actual bottleneck reduction. New tests cover shared selection across all four kinds, zero financial values, more than six newer auxiliary jobs, excluded review/credit evidence, unrelated entities and the index upgrade/downgrade. The broader27-test run retained one artwork expectation failure reproduced with untouched HEAD; focused migration/selection tests pass. No frontend behavior was changed.

### Overlap game cast admission and wake committed demand (November 2026)

Game detail reads now request canonical cast work before their primary metadata wait/composition. Existing-root warm/resolve paths do the same. New-root intent/resolve flights admit cast immediately after primary root publication, before optional character acquisition, through the existing IMDb job and leases. Ordinary metadata scheduler flights do not gain speculative cast acquisition automatically. Public intent remains authorization-gated and browser budgets unchanged; no editor/tracking state is created. Established primary wait_seconds is now forwarded by resolve rather than silently using its default.

New IMDb game-credit admission notifies the local credit scheduler after transaction commit. Notifications cannot race ahead of an invisible uncommitted job. Loop-owned events clean up on shutdown; existing two-second fallback remains for cross-process/external commits. Two-worker concurrency, one-page turns, durable leases, retry dates and30-second error backoff remain. Other metadata component admissions do not wake the credit worker. Browser credit revision/poll reconciliation is unchanged.

The existing game_details_cold750ms control retained every fingerprint, payload size, SQL/provider count: cold27/24/24 reads and12/7/7 writes, one primary provider request; warm20 reads/two writes/no provider calls. Initial responses441/311/304→447/298/294ms; backend primary readiness853/820/821→894/825/820ms. This compatibility harness does not run the cast worker and therefore does not measure cast overlap benefit. Four focused tests, the31-test metadata suite,18 durable cast regressions and the separate commit-wakeup test passed. The gated mapped-game regression runs real canonical cast ingestion to completion while primary provider I/O is still blocked. New-root intent regression queues cast without a detail visit or optional-character completion. Commit-wakeup regression verifies no early wake and a scan within750ms after commit.

After beta deployment d52aa66b, Divine Divinity37783 was confirmed to have its IMDb/IGDB binding but no fetched primary/cast snapshot. Live browser measurements: shell630ms, complete16-source-record credits displayed1054ms (six visible creators), primary content2040ms. This small cast is not representative of a large game's cast or an equal-title before/after speedup. A warm revisit returned primary at318ms and stored creators at323ms. A focus intent for previously unrecorded Neyasnoe179886 returned admission in251ms; without navigating away from37783, its new canonical root133318 had an admitted/leased credit job. SQL confirmed the cast lease before final IGDB publication, retaining unknown/in-progress evidence rather than claiming an empty cast. A concurrent read-only sampler finished before the cold visit and is not used as overlap evidence; the browser observation and gated regression establish overlap. No schema/frontend changes were needed.

### Bounded game-credit revision delivery (November 2026)

The approved game credits route accepts an optional64-character revision token and returns credit_updates with a public revision/waitable flag. Normal/warm reads return immediately. A known pending revision can wait up to15seconds, with SQL connections released between compact public-header observations. At most64 engine/work/revision observations and128 subscribers are admitted per process. Identical subscribers share observation; one subscriber cancelling never cancels another or provider acquisition. Last departure removes timers/tasks. Capacity exhaustion and retry/error cooldowns retain ordinary frontend retry scheduling. Recheck Games approval and refresh the public work after a held read before projecting its response.

IMDb page commits notify local observations immediately. One shared header query every250ms covers other processes, terminal transitions and optional IGDB characters; raw provider payloads and private viewer projections are not cached/shared by observers. The token includes publication/progress/error and optional-character headers. Read the token before projecting content so a concurrent publication cannot pair an old body with a newer token. Actor completion still settles independently of optional character acquisition. The frontend opts only game credit loaders into immediate revision resubscription; other detail resources retain their existing intervals. The proxy forwards cancellation specifically for these held reads, with499 for disconnects.

Five disposable PostgreSQL regressions pass for new cast publication, shared observation/cancellation, timeout/disconnect cleanup, subscriber/capacity fallback, cooldowns, optional-character fallback and approval revocation. Eighteen durable cast ingestion regressions pass.29 focused frontend/proxy tests, Astro checks and build pass. A full frontend run recorded904 passes and the eight unrelated contributor/gallery/Steam fixture failures already present in the working baseline.

Controlled publication-tail comparison used identical one-person data, a200ms deferred publication and no provider calls. One-second interval polling returned802–813ms after publication; the actual revision endpoint returned24–27ms after publication. Total measured wait was1024–1038ms versus268–279ms. Including the publisher, the fast revision sample used15 SELECTs/four writes versus9 SELECTs/three writes for polling that first checked after completion: extra admission/header/authorization work buys lower delivery delay in this short case. Slow waits share at most four compact header reads per second per observation instead of repeatedly projecting full cast per viewer. These are controlled API samples, not browser paint or provider acquisition timings.

Existing game_credits50ms compatibility fingerprints/payloads and18-read/one-to-two-write counters remain identical with zero provider calls. Before cold151/37/40ms,warm40/37/44ms; after173/42/47ms,warm47/48/46ms. This case measures catalogue projection rather than held credit requests; keep its single-round variation separate from the delivery comparison.

Live beta aedf931c: Grounded37104 had a cold credit job. Initial credits returned loading/zero people; an immediate revision GET returned complete66 source records/17 projected people in71ms. Preview DOM updated4.2ms after that response finished downloading, at1.120s from navigation start. Two credit requests settled the load, without the old one-second client retry gap. Divinity: Original Sin37791 completed53 records before its first credit response and used one credit GET, demonstrating settled actor data does not create another observer just because optional metadata remains pending. These are distinct-title live observations, not paired percentile or provider-speed claims. No database migration is required.

### Adaptive foreground title-credit paging (November 2026)

Beta a5b13f4a keeps an empty cold cast's first request at100 records and uses250 for continuations while the canonical GameWorkDemand has unexpired DIRECT demand. A staged refresh with already usable complete cast may start at250. Background/expired demand stays at100. Recheck priority per turn; changing the class's default page budget is not the mechanism. Production and mapper retain one-page turns, existing concurrency and provider admission. Staging eligibility is rechecked under the catalogue write lock; the earlier complete-component lookup is only a sizing hint.

IMDbGameSource accepts bounded internal title page_size100/200/250 with the matching parser maximum. Person paging is unchanged; no public page-size parameter was added. A recognized explicit first/page-size maximum rejection can retry100 once and persist that fallback for the current generation. General GraphQL failures, transport failures, rate limits and entitlements retain their normal error semantics. Total/cursor/duplicate/source-key checks remain. Tests cover promotion, expiry, restarts and switching100→250→100 across duplicate evidence, complete-refresh identity preservation, and persistent fallback. Source/enrichment tests36 and targeted scheduling/fallback checks8 passed; the later bidirectional-cursor check also passed. The existing game_credits50ms compatibility case retains every fingerprint, payload, SQL/provider count; before cold146/38/39ms,warm42/39/40ms, after136/37/44ms,warm38/38/40ms.

`scripts/benchmark_game_credit_paging.py --provider-delay-ms 750 --output .venv/paging.json` compares actual worker ingestion with a legacy100-only reference and adaptive active foreground demand, using the guarded disposable catalogue fixture. Optional --input accepts an exported public source-page array. Never point unit tests at preview/production. A1041-record real public source fixture completed in10.063→5.019s,11→5 provider calls, SQL reads148→79 and writes88→51. SQL counts include result/private-state/warm verification. First publication calls were157→151ms; these exclude the mocked750ms provider delay. Full source-key/role/position/character fingerprints match, private state is retained and a subsequent cached run makes zero provider calls. These are controlled API/SQL timings, not live page-load percentiles.

The final size was selected using a separately owned temporary VPS database, not the beta DB, with concurrent primary-like catalogue-lock probes and private list updates.100/200/250-continuation policies published identical1041-record fingerprints. Maximum publication calls were157/122/151ms, maximum primary-like probe waits145/110/142ms, and maximum list-update durations69/67/66ms. Samples are small (8–14 primary probes), so do not present them as reliable p95 estimates.250 saved one more provider request than200 without a larger worst sampled primary wait than the100 baseline. All temporary benchmark databases were removed; verification found zero remaining anylist_paging_bench databases. Existing local-only test safety guards were kept intact; the VPS run used a standalone owned-database benchmark.

Live public provider probes verify opaque cursor compatibility in both directions: a250-first/100-continuation full1041-row run retained the original ordered fingerprint, and the deployed source adapter returned100 followed by250 from the same title. No catalogue cache was cleared. Live cold casts Witcher2 (193 records) and Tower of Fantasy (145) completed in two pages, storing100+93 and100+45 respectively and displaying first cast before completion. These small casts verify deployment/continuity, not the large-cast call-saving estimate. The independent scheduler gather head-of-line issue remains unchanged for a separately measured follow-up. No migration or frontend change is required.

### Games Browse first-tab startup (November 2026)

Previously `/browse/games` awaited both its initial six-card result read and genre/platform reference acquisition during HTML rendering. The retained Browse shell kept the previous panel visible and its form/results inert until that HTML was ready. A cold provider/reference read therefore blocked showing the destination controls, unlike the existing movie/series progressive shell.

Beta63e1b5b9 makes ordinary Games Browse visits provider-independent shells with existing category/grid/timeline skeletons. A static=1 link retains server-rendered first results for non-JS access. Category shelves and filtered queries load through the existing bounded client retrieval, independently of a shared page-owned facet read. Genre/platform choices hydrate in place; search/sort/year controls remain usable while metadata is pending. Metadata errors get a targeted retry and cannot reset current inputs. Do not cache initial pending empty payloads as complete results, initialize trending's shelf payload on a pending shell, or clear deep-linked genre values before checkbox metadata arrives. Snapshots store settled result startup state and the actual facet readiness rather than replaying stale bootstrap flags. Category busy state belongs to its individual shelves.

Sixteen focused facet/tab/Games Browse tests, Astro checks and build pass. Full frontend:907 passes/eight existing contributor/gallery/Steam fixture failures. Existing game_browse_preview/grid/genre_platform50ms controls retained all fingerprints, payload bytes, SQL read/write and provider counts; no backend retrieval, ranking, eligibility, pagination or private-state authorization changed.

Authenticated beta browser verification deliberately held every Games browse result and facet request: the first Games panel appeared254ms after click with an enabled search/form and no result cards yet. Typing Witcher issued the proper filtered request while metadata remained held. Releasing only facets populated23 genres/five platform groups without resetting the query. Switching to Movies before result release preserved its visible URL; returning to the retained Games panel took1.4ms synchronously and restored19 search cards/query. These are controlled client observations with warm shell infrastructure, not cold-provider completion timings or field INP percentiles.

A direct filtered startup with genre igdb.genre:12, platform pc and Witcher preserved all three values while a synthetic facet503 was shown. Retry restored the checked genre/platform controls, and releasing result acquisition rendered17 filtered cards without error.390px mobile layout had no horizontal overflow. static=1 returned six actual results and23 genres. The earlier warm-backend tab sample showed the Games panel at295ms while the movie panel waited; a roughly one-second two-RAF observation was not established as a separate CPU bottleneck and is not used as an INP or main-thread claim. Normal result completion remains provider-dependent; repeated tabs reuse their initialized panels.

Games profiles start with a grouped 100-row page (`game_list_window`) and
virtualize natural-height rows using measured offsets (56px desktop / 68px mobile
estimates). Nearby reads batch up to 100 rows, with two concurrent requests and a
bounded row/page cache. A complete compact membership/filter/order projection
(`game_list_index`) warms after the first usable screen, separately from detailed
rows (`game_list_rows`). Only complete snapshots enable local queries. Failed,
capped (>10,000), data-saving/slow-network or non-ASCII search paths use complete
server-filtered paging; they must never filter only the acquired row pages.

Compare `game_list_window`, `game_list_index`, `game_list_rows` and the prior
`game_list_complete` on the same fixture. The 2,000-game controlled PostgreSQL
run retained all six original window/complete fingerprints and payload sizes.
Warm curated samples: complete 1,429,775 bytes / 12 SQL reads / 188.54ms;
window 72,094 / 13 / 46.28ms; compact index 265,984 / 3 / 34.37ms;
100 detailed rows 71,190 / 8 / 23.58ms. All performed zero provider calls and
writes. These are single ASGI samples, not production or browser paint timings.
The optional index excludes notes, artwork, achievement/editor data and full
catalogue attributes. Its cap returns complete=false with no partial results.

Verify exact server title collation, literal search characters, microsecond
updated ordering, child/base membership, row-batch privacy, delayed/stale index
publication, pending writes and rollback, local filtering beyond cached rows,
request-free cached sorts/edits, server fallback, bounded DOM/cache, desktop/mobile
fast scrolling, and first/repeated nonzero reload/back restoration. Keep native
image caching and original table styling. Preserve measured geometry when an
index replaces the equivalent server selection; cached local rows should render
without a page-zero network dependency. Do not call separate lazy CDN cover
requests per-entry API loading. Complete data and full scroll extent remain
available independently of the mounted viewport.

Keep fetched row data separate from row elements. The Games panel retains up
to 10,000 row records with a four-million-character serialized-data budget,
protecting nearby rows and pending edits, while retaining at most 450 row
elements. In a 2,000-game browser fixture, two return passes over the same
positions went from 40 row reads and 2,911,810 transferred bytes to zero.
With the optional index unavailable, retain the current query's page positions
and reuse the corresponding row records while scrolling.

Movies, Series and the combined view share the Games virtual list controller,
including its background index, page fallback and row cache. Screen page and
row reads project release and editor context for the requested IDs. The index
uses batched episode/watch evidence for exact progress sorting. Existing complete
profile API callers keep their original response. Run `screen_list_complete`,
`screen_list_window`, `screen_list_index` and `screen_list_rows` with the same
fixture. The complete/window cases also accept the `_movie` and `_series`
suffixes. On 2,001 mixed entries, the warm combined response went from
2,671,777 bytes for the full list to 69,244 for the first 100 rows. The separate
index was 230,399 bytes. All 36 existing screen and Games benchmark fingerprints
and payload sizes matched. Desktop browser checks across the four views showed
no repeat row reads on return sweeps over the same positions.

All four lists use one responsive hover renderer and the browser's HTTP image
cache. At 1× on the browser fixture, IGDB reused the list cover with no new
request. At 2× it selected the sharper cover directly, without a timed switch.
Repeat hovers at either density showed no new image timing entries. A new,
uncached variant can still take time to load. Public CDN images bypass the
service worker's app-shell cache.

### Active quick-search demand (November 2026)

The contributor fixtures include `media_type` in TMDB person-search `known_for` titles, as the live response does. In the paired `actor`, `crew`, `people_combined` and `all_contributors` runs against `1cc2fb76`, all settled result fingerprints, response sizes and warm SQL counts matched. Warm requests made no provider calls. In the curated actor run the verifier fetched one filmography instead of eight (49,056 vs 392,448 provider bytes). The combined people run fetched four instead of eight and crew-only stayed at eight. These are controlled ASGI/provider fixtures. The sparse-catalogue PostgreSQL regression separately verifies that a qualifying shortlist returns the actor without a verification job, and that an excluded shortlist still leaves a pending candidate.

Pair the existing people_combined/all_contributors/studio/negative_studio/game_people_shared controls with test_search_demand_pg, test_game_people_discovery_pg, test_game_company_discovery_pg and test_game_work. The controls do not establish cold IMDb preflight or active-query latency. Test overlapping identities, alias batching, viewer/window isolation, stale generations, cancellation, full-queue reuse, source-header reuse, failures remaining unknown, verified early positives and independent screen qualification.

A full task-start archive versus changed-code game_people_pipeline comparison preserved complete identities, 32 HTTP requests and 48 logical IGDB queries. At 50ms providers: 9.457→9.581s, 2466→2579 reads, 810→807 writes. At 750ms: 16.908→16.919s, 3109→3225 reads, 785→783 writes. Extra compact subscriber reads support scheduling; these are compatibility samples with no active searches, not speedup claims. The five search controls retained all 90 identities and provider counts; category pending flags add about 68–70 response bytes.

Exercise the active write path by sending a stable search ID and generation with contributor requests. An eight-case comparison across three policy modes held result fingerprints, pending states, payload sizes and provider counts constant for all 432 pairs. Across 360 warm pairs, SQL write statements fell from 1,440 to 1,125 and median latency fell from 7.56 ms to 6.62 ms with the shared source cache at baseline. Live cold completion varied with upstream HTTP time.

The Wikidata overlap implementation reused seeded complete statement observations for Hans Zimmer, Bryan Cranston and Troy Baker with identical title/QID sets. Live reverse-step samples were 2,201/476/813 ms before and 27/9/8 ms after, with three upstream requests reduced to zero and two SQL reads per hit. This measures complete cached overlap. Mixed-hit PostgreSQL checks cover missing-only acquisition, newer observations, verified negatives, expiry, ambiguity, coalescing, original proof references and durable bindings after cache eviction. Run test_game_background_pg, test_game_imdb_discovery_source, test_game_imdb_discovery_pg and test_game_imdb_bindings_pg with explicit disposable Games/catalogue DSNs. Run game_people_pipeline_shared at 50 and 750 ms for mapper compatibility.


## Established contributor freshness and release-week credits (November 2026)

Compare baseline `541feaae` with the retained change using the existing
`scripts/benchmark_search.py` cases `game_people_shared`, `studio`,
`negative_studio`, `people_combined` and `all_contributors`, seven warm rounds
across curated/floor-disabled/show-all modes. The local wrapper adds a stable
active search generation to the normal contributor request; it does not replace
fixtures, worker publication or provider instrumentation. Each arm records 150
samples using disposable PostgreSQL and controlled providers, not browser or
live-provider percentiles. All result identities/order, row counts and provider
request counts matched. The nine expired positive cases intentionally changed
pending=true to false, reducing payloads by 14–16 bytes and total expired writes
78→66; expired reads stayed147. Warm totals remained714 reads/336 writes and zero
provider calls. Warm median7.74→6.99ms and expired13.80→13.50ms are small local
observations, not a universal latency claim. Evaluate stale large portfolios
once per request and reuse their eligibility value for both admission and output.

The full shared game-people pipeline retained its published work fingerprint and
24 logical IGDB queries at both50/750ms controlled provider delays. Wall times
were5.721→5.435s and11.010→10.751s; physical requests18→17 and17→17 reflect shared
batching. This protects canonical mapping and provider-lane behavior, rather
than establishing a production speedup. PostgreSQL checks cover current-policy
revalidation, role-specific and cross-domain settlement, no duplicate presence
check for known game contributors, last-slot preference for unknown evidence,
shared-user demand, daily-to-weekly expiry and restartable release scanning.

A separate live IGDB scan against a disposable VPS database found28 eligible
first-week titles in1.404s using one100-row page/one IGDB request. This cohort is
time-dependent. The scan follows the automatic mapper toggle, retains first-week
watch observations on failure and retires exclusions only after a complete scan.
No catalogue schema change or runtime mapper enablement is part of this patch.


Follow-up scan retry verification: all39 `test_game_background_pg` tests passed,
including failures with/without a queued game and provider-priority yield. A
failed discovery scan now delays its own durable stage by max(60s, provider
retry_after), preserves its cursor and never marks an unprocessed game failed.
A priority yield pauses only that scan for one second. This changes exception
scheduling, not successful retrieval, result ranking or provider budgets; the
paired search measurements above remain applicable to the successful path.
