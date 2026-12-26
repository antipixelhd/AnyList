# Benchmark selection and interpretation

Run commands from the repository root using the repository virtualenv (`.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on Unix; resolve from the main checkout root in worktrees). Follow `scripts/benchmark_search.py --help` if CLI flags evolve, and update this reference in the same change.

## Safe setup

- Set `STATISTICS_TEST_DATABASE_URL` to a **disposable** PostgreSQL database named `anylist_test...` (e.g. an ephemeral local Docker `postgres:16` container removed afterward). Never point benchmarks or tests at preview, `beta`, or production databases.
- Write raw JSON outputs to a verified Git-ignored path (e.g. `.local-design/search-browse/` with a `.git/info/exclude` entry). Keep credentials and `.env.providers` out of Git and logs.
- Distinguish measurement environments explicitly:
  - **Controlled ASGI (`scripts/benchmark_search.py`)**: deterministic SQL/provider/payload accounting with simulated `--provider-delay-ms` (not real upstream or browser paint latency).
  - **RAM & concurrency stress (`scripts/stress_ram_budget.py`)**: concurrent warm read-model and RAM-budget pressure against a disposable or staging endpoint.
  - **Off-box realistic multi-user stress**: multi-process `aiohttp` load from a separate machine (never single-process `httpx` on Windows or on-box curl loops that contend for origin CPU) paired with VPS `/proc/<pid>/stat` process-group CPU sampling (`uvicorn_primary`, `uvicorn_readers`, `postgres`, `node_serve`).
  - **Browser checks**: real authenticated desktop/mobile route renders for LCP, image decode, tab/scroll restoration, and progressive reconciliation.

## Case selection (`scripts/benchmark_search.py`)

Repeat `--case` for targeted runs, or use group selectors (`--filters-only`, `--contributors-only`, `--edge-cases-only`, `--stress-only`; omit selectors for the full matrix).

| Affected path | Relevant cases | Notes |
|---|---|---|
| Local quick-search (0-provider fast path) | `quick_local_titles`, `quick_local_names`, `quick_local_studio` | Set `LOCAL_SCREEN_SEARCH_ENABLED=1`, `LOCAL_IGDB_AVAILABLE=1`, `LOCAL_CONTRIBUTOR_SEARCH_ENABLED=1`. Must avoid providers and writes. |
| Local Browse preview (`preview=true`) | `browse_local_movie`, `browse_local_series`, `game_browse_local` | Same three local flags; `show_all` skips preview. Compare `movie_genre_score` and `game_browse_partial_search` separately with local flags off. |
| Title retrieval, ranking, runtime | `movie_exact`, `movie_typo`, `series_exact`, `combined_titles`, `empty_query`, `runtime_timeout` | Core screen retrieval and runtime timeout fallback. |
| Explicit filters | `movie_genre_score`, `date_genre_score`, `movie_streaming`, `movie_cinema`, `movie_released`, `series_airing`, `series_returning`, `series_finished`, `series_cancelled` | Curated, floor-disabled, and show-all profiles. |
| Browse sections & sorting | `default_sections`, `series_sections`, `movie_sections_stream`, `series_sections_stream`, `grid_popular`, `grid_trending`, `grid_score`, `movie_oldest`, `movie_alphabetical` | Streaming cases report `shelf:N:ready_ms`, `complete_ms`, and `complete_provider_requests`. |
| Dates, timelines, country releases | `movie_newest`, `movie_upcoming`, `series_upcoming`, `timeline_text`, `cinema_rereleases`, `details_then_timeline` | Verifies logical premiere identity, rerelease separation, and finalized windows. |
| Screen contributor discovery & filmographies | `actor`, `crew`, `studio`, `negative_studio`, `people_combined`, `all_contributors`, `screen_actor_works`, `screen_crew_works` | Use `--stage-timings`, `--concurrent-readers 8`, `--verification-scheduler`, `--provider-jitter-ms 150`, and `--active-search-demand` for concurrency/scheduling checks. |
| Pagination, refill, failure, auto-expand | `page_two`, `sparse_viewport` (`--browse-window`), `filter_options`, `provider_failure`, `viewer_context`, `auto_combined_empty`, `auto_combined_established`, `auto_separate_empty`, `auto_browse_empty` | Checks cursor stability, viewport refill, and curated-to-broader retry counts. |
| Screen profile lists & activity | `screen_list_complete_series`, `screen_list_window_series`, `screen_activity_profile` | Pair when changing list editor writes or season activity projection. |
| Cold series resolution & episodes | `series_resolve` | Separates `primary_ready_ms`/SQL/bytes from background Seasons completion. |
| Personal Games lists & activity | `game_list_complete`, `game_list`, `game_list_page_two`, `game_list_genre_year`, `game_list_status`, `game_favorites`, `game_favorites_page_two`, `game_activity_profile` | Bounded private-safe projections; zero provider requests. |
| Games browse & quick search | `game_search`, `game_browse_preview`, `game_browse_grid`, `game_browse_pages`, `game_browse_genre_platform`, `game_browse_timeline`, `game_browse_partial_search` | Controlled IGDB payloads and durable page/ranking caches. |
| Games detail, credits, portraits, enrichment | `game_details_cold`, `game_credits`, `game_portraits`, `game_ratings`, `game_metadata`, `game_offers` | Run `game_credits` separately from Games search/browse so fixtures do not trigger unrelated primary hydration. Pair retry changes with `test_enrichment_retry` and the `test_game_*_pg` suites. |
| Cached Games people & studios | `game_person_cached`, `game_person_availability`, `person_tab_availability`, `game_contributor_pages`, `game_company_cached`, `game_company_availability` | Run `game_person_cached` separately from `game_person_availability` (the latter adds a TMDB identity to the fixture). Zero provider calls/writes after verification. |
| Cold Games portfolios & pipelines | `game_person_cold`, `game_company_cold`, `game_people_pipeline`, `game_people_pipeline_shared` | Run individually at both `--provider-delay-ms 50` and `750`. Uses isolated disposable schema; `--rounds`/curation profiles do not apply. Use `--pipeline-people {1,2,3}` to test contention. |

## Common commands

```powershell
# Focused before/after comparison against a trusted local commit
.venv/Scripts/python.exe scripts/benchmark_search.py --case movie_exact --case movie_cinema --baseline-ref BASELINE_SHA --output .local-design/search-browse/before.json
.venv/Scripts/python.exe scripts/benchmark_search.py --case movie_exact --case movie_cinema --output .local-design/search-browse/after.json

# Concurrent screen contributor verification & demand
.venv/Scripts/python.exe scripts/benchmark_search.py --case people_combined --case all_contributors --case studio --case negative_studio --credit-works 5000 --rounds 7 --stage-timings --concurrent-readers 8 --active-search-demand --output .local-design/search-browse/contributors-concurrent.json

# Cold Games portfolio & multi-person pipeline (repeat at --provider-delay-ms 50 and 750)
.venv/Scripts/python.exe scripts/benchmark_search.py --case game_person_cold --case game_company_cold --provider-delay-ms 750 --output .local-design/search-browse/portfolio.json
.venv/Scripts/python.exe scripts/benchmark_search.py --case game_people_pipeline --provider-delay-ms 750 --output .local-design/search-browse/pipeline.json

# Large catalogue / stress run
.venv/Scripts/python.exe scripts/benchmark_search.py --stress-only --local-titles 10000 --credit-works 5000 --output .local-design/search-browse/stress.json
```

## Interpreting profiles and flags

- **Automatic profiles:** `curated` (votes ≥ 250 or popularity ≥ 25, movie runtime ≥ 30, documentary excluded), `floor_disabled` (popularity 0, votes ≥ 250, runtime/category rules kept), and `show_all` (personal curation bypassed, explicit filters kept).
- **`--baseline-ref` limits:** Loads selected core modules from a trusted local commit without changing routes, models, frontend, or fixtures. For route, schema, or scheduler rewrites, compare two isolated checkouts instead.
- **`--stage-timings`:** Inclusive wall-clock durations; overlapping branches and summed worker provider waits are not additive. `evidence_credit_rows` counts credit records returned to Python (warm header hits return `0`).
- **`--skip-contributor-relevance`:** Benchmark-only control to isolate bounded eligibility cost; never treat it as a product setting or normal performance target.
- **Cold vs warm separation:** `cold` resets in-process and durable caches; `warm` verifies zero-provider/zero-write reuse; `expired` verifies deduplicated refresh admission. Always compare result fingerprints, totals, pagination completeness, and pending states—a faster run with altered membership or dropped verification is a regression unless intentionally requested.
