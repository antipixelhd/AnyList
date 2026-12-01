# Read-model migration progress

## 1.3.5–1.3.9 Pre-migration baseline

**Status** In progress.

- Phase 1 owner approval was recorded in [`7dd0439c`](https://github.com/antipixelhd/AnyList/commit/7dd0439ce4f5ca81089e3f84036d3029e02f18d0). This is the pinned pre-migration application revision. Its [beta deployment](https://github.com/antipixelhd/AnyList/actions/runs/46686618724) succeeded.
- The [historical stress results](../../scripts/stress/RESULTS.md) predate the required k6 workload. The pinned revision's production frontend build and existing isolated authenticated smoke passed. The smoke completed a 48-item synthetic Jellyfin pull with zero errors.
- The new [baseline runner](../../scripts/stress/read-model-baseline.py) and [workload](../../scripts/stress/read-model-baseline.js) reuse the private VPS stress stack. Their [settings and operating instructions](../../scripts/stress/README.md#read-model-capacity-baseline) pin the comparison inputs before measurement.
- No manual approval applies to the baseline. The next action is to pass the four-user k6 calibration, then run the staircase on a fresh isolated fixture at the pinned revision and record the first failing level and the evidence.
