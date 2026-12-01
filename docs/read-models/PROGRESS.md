# Read-model migration progress

## 1.3.5–1.3.9 Pre-migration baseline

**Status** Complete.

- Phase 1 owner approval was recorded in [`7dd0439c`](https://github.com/antipixelhd/AnyList/commit/7dd0439ce4f5ca81089e3f84036d3029e02f18d0). This is the pinned pre-migration application revision. Its [beta deployment](https://github.com/antipixelhd/AnyList/actions/runs/46686618724) succeeded.
- The [historical stress results](../../scripts/stress/RESULTS.md) predate the required k6 workload. The pinned revision's production frontend build and existing isolated authenticated smoke passed. The smoke completed a 48-item synthetic Jellyfin pull with zero errors.
- The [baseline runner](../../scripts/stress/read-model-baseline.py) and [workload](../../scripts/stress/read-model-baseline.js) were introduced in [`4df3c319`](https://github.com/antipixelhd/AnyList/commit/4df3c319bfcbbb3850be3d6ae168c8958e6ab52d). Its [beta deployment](https://github.com/antipixelhd/AnyList/actions/runs/46689588513) succeeded. The [operating instructions](../../scripts/stress/README.md#read-model-capacity-baseline) pin the comparison inputs.
- On the pinned application revision, four focused PostgreSQL checks passed for the movie freshness contract, catalogue access, provider failure recovery and private ratings. The four-user k6 calibration passed with 44 successful HTTP journeys and 21 successful browser probes across all six categories. The browser excludes external HTTPS so synthetic CDN requests cannot delay visible-content detection.
- The [accepted reference evidence](1.3-baseline.md) records the first failing level at 100 users. The cold share was 9.98%, one cold HTTP detail timed out, and five browser journeys exceeded the two-second stop threshold. All 83 production health probes passed. Subsequent controlled checks confirmed a missing-title 404, a visible correction in 31.6 ms, and isolation of concurrent viewer edits.
- The measured seed and manifest were archived privately with verified checksums. The 200- and 500-user required levels carry forward to qualification after remediation. No manual approval applies. Start [2.1 Foundation](2.2-movies.md#21-foundation-and-22-movie-detail) by tracing the reusable source revision and publication primitives and defining the numbered implementation steps.
