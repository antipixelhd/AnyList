#!/usr/bin/env bash
# Run as an unprivileged user inside an isolated network namespace on Linux.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
root=$PWD
if [[ $(id -u) == 0 || $(readlink /proc/self/ns/net) == $(readlink /proc/1/ns/net) ||
      "$root" != /tmp/anylist-stress-* ]]; then
    echo 'Expected an unprivileged private network namespace and a fresh /tmp/anylist-stress-* directory.' >&2
    exit 1
fi
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy PREVIEW_SLOT
export DATABASE_URL=postgresql+asyncpg://anylist_stress@127.0.0.1:57639/anylist_test_stress
export SECRET_KEY=$("$root/runtime/bin/python" -c 'import secrets; print(secrets.token_hex(32))')
export APP_VERSION=stress ANYLIST_STRESS_NAMESPACE=private
export TMDB_API_KEY=synthetic IGDB_CLIENT_ID=synthetic IGDB_CLIENT_SECRET=synthetic
export TZ=UTC NODE_ENV=production HOST=127.0.0.1 BACKEND_PORT=57640 PORT=57641
export SERVER_URL=http://127.0.0.1:57641 XDG_DATA_HOME="$root/state/data" XDG_CACHE_HOME="$root/state/cache"
export DATA_DIR="$root/state/data"
export PYTHONPATH="$root/backend" PGHOST=127.0.0.1 PGPORT=57639 PGUSER=anylist_stress
pg=/usr/lib/postgresql/16/bin
python="$root/runtime/bin/python"
state="$root/state"
split_catalogue=0
if [[ ${1:-} == '--split-catalogue' ]]; then
    split_catalogue=1
    shift
fi
if (( split_catalogue )); then
    export CATALOGUE_WORKER_MODE=external
else
    export CATALOGUE_WORKER_MODE=embedded
fi
if [[ -n ${STRESS_CATALOGUE_POOL_SIZE:-} || -n ${STRESS_CATALOGUE_POOL_OVERFLOW:-} ]]; then
    if (( ! split_catalogue )) || [[ ! ${STRESS_CATALOGUE_POOL_SIZE:-} =~ ^[1-9][0-9]*$ ||
          ! ${STRESS_CATALOGUE_POOL_OVERFLOW:-} =~ ^[0-9]+$ ]]; then
        echo 'Catalogue pool overrides require split mode, a positive size and nonnegative overflow.' >&2
        exit 1
    fi
fi
baseline=0
viewer_state=0
activity_burst=0
restore_seed=0
if [[ ${STRESS_RESTORE_SEED:-0} == 1 ]]; then
    restore_seed=1
fi
if [[ ${1:-} == '--read-model-baseline' ]]; then
    baseline=1
    shift
elif [[ ${1:-} == '--viewer-state' ]]; then
    viewer_state=1
    export STRESS_VIEWER_TRACE=1
    shift
elif [[ ${1:-} == '--activity-burst' ]]; then
    activity_burst=1
    shift
fi
if [[ ${STRESS_REUSE:-0} == 1 ]]; then
    test -f "$state/fixture.json"
else
    mkdir "$state"
fi
"$python" - <<'PY' >"$state/runtime-config.json"
import json
import os
from core.config import settings
config = {name: getattr(settings, name) for name in (
    'database_pool_size', 'database_pool_overflow', 'api_read_workers',
    'sync_concurrency', 'catalogue_worker_mode')}
if os.getenv('STRESS_CATALOGUE_POOL_SIZE'):
    config['catalogue_database_pool_size'] = int(os.environ['STRESS_CATALOGUE_POOL_SIZE'])
    config['catalogue_database_pool_overflow'] = int(os.environ['STRESS_CATALOGUE_POOL_OVERFLOW'])
print(json.dumps(config))
PY

started_pg=0
shutdown() {
    local status=$?
    for pid in ${load_pid:-} ${frontend_pid:-} ${app_pid:-} ${fixture_pid:-} ${catalogue_pid:-}; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    wait || true
    if (( started_pg )); then
        if ! "$pg/pg_ctl" -D "$state/postgres" -w stop -m fast; then
            echo "Could not confirm PostgreSQL shutdown. Retaining $state/postgres" >&2
            return 1
        fi
        # Only a fresh state directory created by this invocation is disposable.
        if (( status == 0 )) && [[ ${STRESS_REUSE:-0} != 1 && ${STRESS_KEEP_DB:-0} != 1 ]]; then
            rm -rf -- "$state/postgres"
        fi
    fi
}
trap shutdown EXIT
trap 'exit 143' TERM INT

if [[ ${STRESS_REUSE:-0} != 1 ]]; then
    "$pg/initdb" -D "$state/postgres" --locale=C.UTF-8 -U "$PGUSER" --auth=trust >"$state/init.log" 2>&1
fi
"$pg/pg_ctl" -D "$state/postgres" -l "$state/postgres.log" -w start \
    -o "-h 127.0.0.1 -p $PGPORT -k $state -c shared_buffers=128MB -c max_connections=100 -c effective_cache_size=4GB -c shared_preload_libraries=pg_stat_statements -c log_lock_waits=on -c track_io_timing=on"
started_pg=1
if [[ ${STRESS_REUSE:-0} == 1 ]]; then
    if [[ ${STRESS_MIGRATE:-0} == 1 ]]; then
        (cd "$root/backend" && "$python" -m alembic upgrade head) >"$state/migrations.log" 2>&1
    fi
    "$python" "$root/scripts/stress/fixture.py" "$state/fixture.json" --refresh-tokens
else
    "$pg/createdb" anylist_test_stress
    if (( viewer_state || restore_seed )); then
        test -f "$root/seed.dump" && test -f "$root/fixture.json"
        "$pg/pg_restore" -e --no-owner --no-privileges -d anylist_test_stress "$root/seed.dump"
        cp "$root/fixture.json" "$state/fixture.json"
    fi
    (cd "$root/backend" && "$python" -m alembic upgrade head) >"$state/migrations.log" 2>&1
    if (( viewer_state || restore_seed )); then
        if [[ -f "$root/activate-profile-placements.sql" ]]; then
            "$pg/psql" -X -q -v ON_ERROR_STOP=1 -d anylist_test_stress -f "$root/activate-profile-placements.sql"
        fi
        "$python" "$root/scripts/stress/fixture.py" "$state/fixture.json" --refresh-tokens
        if (( viewer_state )); then
            "$pg/psql" -X -q -v ON_ERROR_STOP=1 -d anylist_test_stress -f "$root/scripts/stress/viewer-state-fixture.sql"
        fi
    else
        "$pg/psql" -X -q -d anylist_test_stress -c 'CREATE SCHEMA stress_metrics; CREATE EXTENSION pg_stat_statements WITH SCHEMA stress_metrics;'
        "$python" "$root/scripts/stress/fixture.py" "$state/fixture.json" "${STRESS_ACCOUNTS:-400}"
    fi
    if (( baseline && restore_seed )); then
        # A logical restore has no column statistics. Collect the catalogue's
        # ranking statistics before the workload or a background worker starts.
        "$pg/psql" -X -q -v ON_ERROR_STOP=1 -d anylist_test_stress -c 'ANALYZE;'
    fi
    if (( baseline )) && [[ $# == 0 ]]; then
        "$pg/pg_dump" -Fc -d anylist_test_stress -f "$state/seed.dump"
    fi
fi
"$python" "$root/scripts/stress/server.py" jellyfin >"$state/jellyfin.log" 2>&1 &
fixture_pid=$!
"$python" "$root/scripts/stress/server.py" >"$state/backend.log" 2>&1 &
app_pid=$!
if (( split_catalogue )); then
    catalogue_env=()
    if [[ -n ${STRESS_CATALOGUE_POOL_SIZE:-} ]]; then
        catalogue_env=("DATABASE_POOL_SIZE=$STRESS_CATALOGUE_POOL_SIZE"
                       "DATABASE_POOL_OVERFLOW=$STRESS_CATALOGUE_POOL_OVERFLOW")
    fi
    env "${catalogue_env[@]}" "$python" "$root/scripts/stress/server.py" catalogue >"$state/catalogue.log" 2>&1 &
    catalogue_pid=$!
    printf '%s\n' "$catalogue_pid" >"$state/catalogue-pid"
fi
(cd "$root/frontend" && exec node scripts/serve.mjs) >"$state/frontend.log" 2>&1 &
frontend_pid=$!
printf '%s %s %s\n' "$app_pid" "$frontend_pid" "$fixture_pid" >"$state/pids"

ready=0
for attempt in $(seq 1 40); do
    if curl -fsS --max-time 1 "http://127.0.0.1:$BACKEND_PORT/health" >"$state/health.json" 2>/dev/null &&
       curl -fsS --max-time 1 "$SERVER_URL/login" >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep .5
done
test "$ready" = 1
if (( viewer_state )); then
    "$python" "$root/scripts/stress/viewer-state.py" "$state" "$@" &
    load_pid=$!
    printf '%s\n' "$load_pid" >"$state/load-pid"
    wait "$load_pid"
    exit
fi
if (( activity_burst )); then
    "$python" "$root/scripts/stress/activity-burst.py" "$state" "$@" &
    load_pid=$!
    wait "$load_pid"
    exit
fi
"$python" "$root/scripts/stress/load.py" "$state/fixture.json" "$state/unused.jsonl" --smoke
if (( baseline )); then
    "$python" "$root/scripts/stress/read-model-baseline.py" "$state" "$@" &
    load_pid=$!
    wait "$load_pid"
    exit
fi
if [[ ${1:-} == '--smoke' ]]; then exit 0; fi
"$pg/psql" -X -q -d anylist_test_stress -c 'SELECT stress_metrics.pg_stat_statements_reset();' >/dev/null

"$python" "$root/scripts/stress/load.py" "$state/fixture.json" "$state/results.jsonl" "$@" &
load_pid=$!
printf '%s\n' "$load_pid" >"$state/load-pid"
wait "$load_pid"
"$pg/psql" -X --csv -d anylist_test_stress >"$state/sql.csv" <<'SQL'
SELECT calls, round(total_exec_time::numeric, 2) AS total_ms,
       round(mean_exec_time::numeric, 3) AS mean_ms, rows, shared_blks_hit,
       shared_blks_read, temp_blks_written, query
FROM stress_metrics.pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
  AND query !~* '^(INSERT INTO (users|media|tracked_entries|catalogue_entities|game_entries|user_profile_data)|CREATE|ALTER|ANALYZE)'
ORDER BY total_exec_time DESC LIMIT 30;
SQL
if [[ ${API_READ_WORKERS:-0} != 0 ]]; then
    "$python" "$root/scripts/stress/verify_read_workers.py" "$state" >"$state/read-worker-recovery.json"
fi
if (( split_catalogue )); then
    "$python" "$root/scripts/stress/verify_catalogue_worker.py" "$state" "$catalogue_pid" >"$state/catalogue-recovery.json"
fi
