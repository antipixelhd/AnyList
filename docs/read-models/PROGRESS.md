# Read-model migration progress

## 1.3.5–1.3.9 Pre-migration baseline

**Status** Complete.

- Phase 1 owner approval was recorded in [`7dd0439c`](https://github.com/antipixelhd/AnyList/commit/7dd0439ce4f5ca81089e3f84036d3029e02f18d0). This is the pinned pre-migration application revision. Its [beta deployment](https://github.com/antipixelhd/AnyList/actions/runs/46686618724) succeeded.
- The [historical stress results](../../scripts/stress/RESULTS.md) predate the required k6 workload. The pinned revision's production frontend build and existing isolated authenticated smoke passed. The smoke completed a 48-item synthetic Jellyfin pull with zero errors.
- The [baseline runner](../../scripts/stress/read-model-baseline.py) and [workload](../../scripts/stress/read-model-baseline.js) were introduced in [`4df3c319`](https://github.com/antipixelhd/AnyList/commit/4df3c319bfcbbb3850be3d6ae168c8958e6ab52d). Its [beta deployment](https://github.com/antipixelhd/AnyList/actions/runs/46689588513) succeeded. The [operating instructions](../../scripts/stress/README.md#read-model-capacity-baseline) pin the comparison inputs.
- On the pinned application revision, four focused PostgreSQL checks passed for the movie freshness contract, catalogue access, provider failure recovery and private ratings. The four-user k6 calibration passed with 44 successful HTTP journeys and 21 successful browser probes across all six categories. The browser excludes external HTTPS so synthetic CDN requests cannot delay visible-content detection.
- The [accepted reference evidence](1.3-baseline.md) records the first failing level at 100 users. The cold share was 9.98%, one cold HTTP detail timed out, and five browser journeys exceeded the two-second stop threshold. All 83 production health probes passed. Subsequent controlled checks confirmed a missing-title 404, a visible correction in 31.6 ms, and isolation of concurrent viewer edits.
- The measured seed and manifest were archived privately with verified checksums. The 200- and 500-user required levels carry forward to qualification after remediation. No manual approval applies. Start [2.1 Foundation](2.2-movies.md#21-foundation-and-22-movie-detail) by tracing the reusable source revision and publication primitives and defining the numbered implementation steps.

## 2.1 Foundation

**Status** Complete.

- Starts from the completed baseline checkpoint at `8928e9a5`, whose [beta deployment](https://github.com/antipixelhd/AnyList/actions/runs/46692758109) succeeded. The [implementation steps](2.2-movies.md) define the initial shared document, its source revisions and the authorized fallback.
- [Shared storage](../../backend/core/read_models.py) records and checks transactional source revisions, preserves the last good payload through a rollback, and runs the route's current authorization before lookup or live fallback. [Migration mt108](../../backend/migrations/versions/mt108_read_model_foundation.py) captures screen metadata, catalogue entities, and legacy links.
- Disposable PostgreSQL reached mt108. Four [foundation checks](../../backend/tests/test_read_models_pg.py) and two [existing revision checks](../../backend/tests/test_metadata_revision_pg.py) passed. The production-style authenticated stress smoke passed, including a 48-item synthetic sync. Ruff and whitespace checks passed.
- Foundation shipped in `327ec669`. The [beta deployment](https://github.com/antipixelhd/AnyList/actions/runs/46694524180) passed. VPS checks confirmed the exact checkout, database revision `mt108_read_model_foundation`, backend health, and HTTP 200 on the frontend login route. The private evidence is at `~/.local/share/anylist-stress-evidence/read-models/foundation-mt108/`. No manual approval applies. Continue with 2.2 Movie detail.

## 2.2 Movie detail

**Status** In progress.

- Starts from the deployed foundation at `327ec669`. Trace the existing title assembler and sibling section requests, then add a versioned movie first-screen document with a local fallback.
- Implemented the [numbered movie-detail steps](2.2-movies.md) using the existing assemblers and provider freshness policies. The first screen and People use [the prepared movie projection](../../backend/core/movie_read_model.py). The rollout defaults on for beta and supports `MOVIE_DETAIL_READ_MODEL=false`.
- Disposable PostgreSQL applied mt109. Ten [movie](../../backend/tests/test_movie_read_model_pg.py), [foundation](../../backend/tests/test_read_models_pg.py), and People checks passed. The four-user production-style k6 smoke completed 46 HTTP journeys without failures and passed all six browser categories. The cold completion p95 was 1.18 s from three browser samples. The same run verified a missing-title 404, a visible correction in 29.5 ms, and isolation of concurrent viewer edits. Ruff and whitespace checks passed.
- The manual owner gate applies after the deployed movie checks. The next action is to verify the beta deployment and mt109, compare the deployed desktop and mobile examples, and open the approval gate.
