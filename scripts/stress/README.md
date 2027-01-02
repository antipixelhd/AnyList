# AnyList mixed-load benchmark

The driver sends authenticated HTTP through a matching production Astro build,
its API proxy and the real API/read-worker code. PostgreSQL uses the repository
migrations. Normal catalogue, metadata, statistics and sync code runs. Use only a
disposable database in a private network namespace; never a deployment database.

## Run

Provision `backend/`, `scripts/stress/`, `runtime/` (Python dependencies), and a
matching production `frontend/` build/runtime in a new `/tmp/anylist-stress-*`
directory without `.env` files or provider credentials. Ubuntu PostgreSQL 16,
`pg_stat_statements`, systemd, curl and Node are required.

```sh
root=/tmp/anylist-stress-example
sudo systemd-run --unit=anylist-stress-example --uid="$(id -un)" \
  -p PrivateNetwork=yes -p CPUQuota=300% -p CPUWeight=60 -p IOWeight=60 \
  -p MemoryMax=5G -p LimitNOFILE=16384 -p RuntimeMaxSec=1500 \
  -E STRESS_ACCOUNTS=500 -E STRESS_LIBRARY_SIZE=200 -E STRESS_RANKINGS=1 \
  -E API_READ_WORKERS=2 -E CATALOGUE_WORKER_MODE=external \
  -E DATABASE_POOL_SIZE=10 -E DATABASE_POOL_OVERFLOW=10 \
  /bin/bash "$root/scripts/stress/run-isolated.sh" --split-catalogue \
  --users 80 160 500 --seconds 40 --think 3.5 --prime \
  --probe-rounds 24 --client-shards 16 --cold-fraction .04
```

Attach `monitor.py` from the host namespace, passing the exact unit name,
`$root/state/host.jsonl` and a host-local deployment health URL. It stops only
that benchmark after three failed/>1s probes or host available RAM below 2 GiB.
The operator needs permission to read the benchmark PIDs and stop its unit.

```sh
python3 "$root/scripts/stress/monitor.py" anylist-stress-example "$root/state/host.jsonl" "$PEER_HEALTH_URL"
python3 "$root/scripts/stress/summarize.py" "$root/state/results.jsonl" --host "$root/state/host.jsonl"
```

Use `--smoke` for authenticated route/full-sync calibration. After a successful
fresh run and confirmed shutdown, the runner removes only `state/postgres`.
It preserves results, logs, fixtures and seed dumps. Set `STRESS_KEEP_DB=1`
on the first run to keep a cluster for multiple tests. Failed runs and reused
clusters retain their data for inspection. Remove them after the last test or
diagnostic. Reuse with
`STRESS_REUSE=1` only after archiving the previous top-level output files;
`STRESS_MIGRATE=1` explicitly upgrades that disposable database. For a paired
comparison, stop the lab and restore the same saved database snapshot before
each arm. Collect results and remove the stopped lab afterward. Raw artifacts
and synthetic tokens belong under ignored `.cloud-runtime`, not Git.

## Workload and interpretation

Defaults: 400 accounts, 80 screen entries/account, 24 games/account, 6,000 titles
and 2,000 games. Library size accepts 1..500. A quarter of accounts have a
synthetic Jellyfin connection; full pulls read 48 films. The mix includes screen
and game SSR/details, searches, contributors, browse, lists, connections/status,
manual edits and manual syncs. Automatic mapper/enrichment/statistics jobs remain
active. Five-minute scheduled account pulls require a longer run to be covered.

`--prime` warms twelve shared keys. `--cold-fraction` varies keys, not a guaranteed
cache-miss rate. `STRESS_RANKINGS=1` populates IMDb ranking evidence on warm fixture
documents, preserving cold JSON-null stubs. Setup commits bounded batches before
starting any application workers. `--probe-rounds` records serial single-user
latencies first. `--client-shards 16` bounds generator connection-pool overhead;
use the same setting for both arms. Changing think time changes offered load.

TMDB/IGDB/IMDb/Wikidata responses are synthesized at the HTTP transport with
100ms delay. Jellyfin serves loopback HTTP with 60ms delay. This measures real
application/SQL/HTTP work, not live provider quotas, CDN images or browser paint.
`rps` counts attempts over scheduled duration; successful req/s includes drain
time. Percentiles include failures. Sync completions use the stage deadline.

The cgroup includes the driver, API/readers, catalogue, PostgreSQL, Astro and
synthetic upstream. Attribute CPU by the recorded per-PID counters, not a busy
core. Short-lived PostgreSQL processes may be undercounted. Inspect outside-host
CPU, quota throttling, pool/queue/lock telemetry and deployment probes together.
Effective non-secret settings are saved in `runtime-config.json`.

Reader recovery checks replacement, active sync preservation, committed edits,
viewer privacy and write rejection. Catalogue recovery checks one owner,
standby takeover, queued publication and warm database replay. Optional
`STRESS_PROFILE=1` captures process-CPU stacks/origins; leave it off for capacity
comparisons. Collect shutdown metrics after normal process exit.

## Runtime ownership

`main:app` remains the normal entry point. `application.create_app` builds
explicit primary/reader roles with one shared lifecycle and client cleanup.
Routes opt into supervised readers with `@reader` next to their API declaration;
new routes default to the primary. Router order and path constraints are
preserved. Writes, wrapped endpoints (including rate-limit decorators), and
requests subject to configured global limits retain one primary owner. Proxy
forwarding headers are replaced from the primary's ASGI context; reader listeners
trust only loopback proxy headers and must stay private.

`API_READ_WORKERS` defaults to 0. `CATALOGUE_WORKER_MODE` defaults to `embedded`;
external mode requires a separately supervised `python -m core.catalogue_worker`
with the same configuration. Its advisory-lock coordinator needs a direct or
session-pooled PostgreSQL connection. Budget pool connections per process plus
that coordinator. `SYNC_CONCURRENCY` defaults to 1; increasing it trades CPU
headroom against queue throughput and needs its own measurement.

## Focused measurements

- `scripts/benchmark_search.py`: existing result/order, SQL, payload and provider
  controls; see its case selectors and the search-results-performance skill.
- `scripts/benchmark_account_prepare.py`: account matching and payload cost.
- `scripts/benchmark_page_context.py`: full/light page context and legacy parity.
- `scripts/benchmark_publication.py`: identities, season receipts and cached sync.
- `scripts/benchmark_browse_index.py`: ranking plans/order and metadata write cost.

Use their explicit disposable test-URL environment variables and `--help`.
Microbenchmarks do not establish whole-system capacity. Apply repository migrations
before starting updated workers. Regression tests retain transaction cutoffs,
private viewer state, cancellation and migrated expression-index compatibility.

For the activity publisher, run the isolated runner with
`--split-catalogue --activity-burst 64`, at least 65 fixture accounts, and the pinned
`STRESS_K6` executable. Enable `ACTIVITY_CARDS_READ_MODEL` in both arms. Each
editor makes eight authenticated movie and game requests, including rating and
playtime reversions and movie deletion. An independent observer polls Following
twice per second. Compare `activity-burst-results.json` across fresh disposable
fixtures. It separates source writes from publisher statements and records idle
polls, database WAL and buffer work, cgroup CPU, the queue drain, and verification
of final list and card state. The private fixture containing session tokens stays
outside the evidence archive.

[Recorded results and verification limits](RESULTS.md)

## Read-model capacity baseline

The [migration plan](../../docs/read-models/1.3-acceptance.md) uses the same
isolated runner, synthetic providers, host guard and production Astro entry
points. Provision the reference app at `7dd0439c` with its frozen Python
lockfile and `npm ci`. Overlay this workload and runner when using the pinned
reference. Use k6 v2.3.0 and Playwright's Chromium headless shell from
`playwright@1.58.2` (Chromium revision 1208). Set `STRESS_K6` and
`K6_BROWSER_EXECUTABLE_PATH` to their absolute paths. On the VPS pass
`K6_BROWSER_ARGS=no-sandbox,disable-dev-shm-usage` inside the unprivileged,
private network systemd unit. The browser probe aborts external HTTPS requests
so failed requests to synthetic CDN names cannot delay the lab's HTTP pages.
For Linux arm64 the
[k6 release archive](https://github.com/grafana/k6/releases/tag/v2.3.0) has
SHA-256 `5ca3433e8201da72a284aaa241a1bb5fb47f4abb4e384d39410ddd8062f49b90`.

Use the systemd limits in the example with 2,001 synthetic accounts, 200
screen entries per account, 24 game entries per account, ranking evidence,
two readers and an external catalogue owner. Keep the 10+10 connection pools
and one sync slot. Run `--split-catalogue --read-model-baseline`. Add
`--smoke` with at least five accounts to calibrate the driver on a disposable
fixture before measurement. Use `--controls` to repeat only the missing-title,
local-correction and concurrent-viewer checks. Retain the full-run `seed.dump` and fixture
manifest privately. Restore the logical dump to a freshly initialized private
PostgreSQL instance before the candidate arm, then use `STRESS_REUSE=1` and
`STRESS_MIGRATE=1` to refresh sessions and apply candidate migrations. The
fixture manifest contains synthetic credentials.

Each measured level lasts 60 seconds with a 30-second cooldown and 3.5
seconds of think time after each HTTP journey. A repeatable 20-iteration
sequence assigns nine warm screen details (movie and series), one cold
screen detail, three browse, three direct search, two profile lists and two
edits. Cold IDs have local metadata, are first visits to their detail route,
and come from disjoint pools for each level and the browser. The browser
probes the corresponding visible results and editor controls from a
dedicated account. It measures the cold detail overview and cast preview
separately. The one-user sample is a serial HTTP reference with one browser
probe in parallel. Optional galleries and real CDN transfer are outside the
measurement.

Use per-journey failure below 1%, first-content p95 below 2 seconds and
return to the pre-stage sync backlog after cooldown as escalation criteria.
Report first-content p95 over one second and cold completion p95 over three
and five seconds separately. The capacity goal is 3x successful journeys/s
at equal responsiveness and reliability with the same VPS resource limits.
Capture the paired stage JSONL and host monitor before comparing. SQL bytes
report PostgreSQL buffer work and WAL, and HTTP timings measure an entire
journey. Report browser first-content and cold completion independently.

For integrated qualification, set `STRESS_REQUEST_LEDGER_ARM=reference` or
`candidate` on the corresponding production build. These HTTP journeys replay
the [observed request groups](../../docs/read-models/2.9.1-requests.md#pinned-reference-replay).
They use detail readiness from the HTML, reuse facets within a virtual user's
session, follow Browse continuations when the first window is short, and
include the reference list's first extra window and index where applicable.
Record browser probe measurements separately.

With `STRESS_RESTORE_SEED=1`, put the verified `seed.dump` and `fixture.json`
at the fresh lab root. The runner restores and migrates that disposable
database, refreshes the fixture tokens, and uses the same provider simulation
and workers. It analyzes the restored media catalogue before starting the
workload or workers so both arms have planner statistics for catalogue reads.
If the deployed candidate uses indexed placement capture, place
the corresponding guard-checked activation SQL at
`activate-profile-placements.sql` at the lab root. Its database and revision
guards must target the disposable schema.

Use `STRESS_CAPACITY_LEVELS=1` for the one-client calibration. Omit it for
the required staircase. Use a strictly increasing comma-separated list when
bracketing passing and failing levels. This setting retains the measured
stage duration, pacing and cooldown.

### Representative warm capacity

Set `STRESS_REPRESENTATIVE=1`, the corresponding `STRESS_REQUEST_LEDGER_ARM`
and explicit `STRESS_CAPACITY_LEVELS`. Keep this diagnostic separate from
the pinned qualification run. Use the same seed, engine settings, worker
mode and resource limits in both arms. The initial paired comparison uses
the existing 60-second stage, 30-second cooldown and 3.5-second think time.
Virtual users stagger initial starts by up to 3.2 seconds. They request
their own screen lists (30%), Profile Overview (10%), already opened
screen details (40%) and Movies Browse (20%). This represents that set of
screen journeys. Games, edits and deliberate first visits are outside this mix.
Keep the original workload for fresh-browser probes and cold detail work.

Use k6 for HTTP journeys and run the warm browser probe alongside it.
Install the pinned tool with
`npm install --prefix /path/to/browser-tools --save-exact playwright-core@1.58.2`. Set
`STRESS_PLAYWRIGHT_MANIFEST` to that directory's absolute `package.json`
path. The probe uses the pinned Chromium executable above and reuses one
browser context without request interception. It primes the four paths
before recording when the expected content is visible in the viewport
after first contentful paint. Retain the raw `warm-browser-*.jsonl` traces.
Require five successful samples per category, with no probe failures.
The workload annotates the actual traffic shares. A category more than
three percentage points from its target invalidates the stage.

Use the last completed HTTP journey to measure k6 drain time. Take the SQL
snapshot at the end of the measured stage and check queue recovery after
the fixed cooldown, independently of browser teardown.

The sync driver rotates the normal full Jellyfin connection request through
connected accounts in the active cohort. The initial comparison pins the
existing 48-item fixture and `STRESS_JELLYFIN_MS=1200` in both arms. It targets
the nearest whole number of users to 5%, rounding ties up, with a minimum of
one. Set `SYNC_CONCURRENCY` equally in both labs and at least as high as the
largest requested level needs. Report its value alongside the fixture delay,
since the deployed and original stress configuration can have fewer slots.
Probe executing users after sync admission. The stage must reach its target
in at least 80% of 250 ms samples after the first five seconds. Retain the raw
overlap samples, admitted and completed work, any error and queue recovery.
The refill loop checks turnover separately. Use fresh labs for short upper
brackets so the fixture's first scheduled pull batch does not displace the
requested cohort. Report scheduled-batch runs with their observed overlap.
The existing first-content, failure and cooldown limits still apply.

If turnover between jobs keeps execution below the target, rerun with
`STRESS_REPRESENTATIVE_RESERVE=1` and set `SYNC_CONCURRENCY` to the exact
target at every requested level. The driver keeps at most twice the target
number of jobs in flight, counting both waiting and executing jobs. The
application limits simultaneous execution to the configured slots. The
independent sampler and queue recovery check still apply. Report the in-flight
limit and actual overlap alongside the measured user count.

### Connection pool diagnostics

Set `STRESS_POOL_PROBE=1` on an isolated run to capture SQLAlchemy connection
acquisition, checked-out time, physical connection creation and per-checkout
cursor execution time. For a beta topology comparison use the embedded
catalogue worker and `API_READ_WORKERS=0`. Keep the seed, other environment
settings, k6 mix, sync exposure, browser probe and resource ceilings identical.
Vary only `DATABASE_POOL_SIZE` and `DATABASE_POOL_OVERFLOW`.

Run `python3 scripts/stress/summarize_pool.py /path/to/lab/state` after the
lab stops. The outputs include the whole stage and its first five seconds.
Acquisition includes pool wait, connection setup and the liveness check.
Time outside cursor execution includes ORM work, transaction cleanup,
network waits and scheduling delays. It is not a direct measure of idle time.
The per-process reports retain up to 20,000 recent events per category and
disclose dropped samples. Preserve the host log and process reports with
the benchmark evidence.

For a catalogue process comparison, keep API read workers at zero in both
arms. Use `--split-catalogue` for the external arm and set
`STRESS_CATALOGUE_POOL_SIZE` and `STRESS_CATALOGUE_POOL_OVERFLOW` to partition
the application pool budget. These settings apply only to the lab catalogue
process. Include one connection for the catalogue ownership lease and one
for the Games mapper lock in both layouts. The runtime manifest records
the overrides. Keep PostgreSQL, the app processes, and the load generators
within the same lab CPU and memory quota across arms.
