"""Run the pinned read-model comparison staircase inside the existing stress lab."""

import asyncio
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import asyncpg
import httpx

from fixture import check_environment
from load import BACKEND, FRONTEND, Stage

LEVELS = (1, 100, 200, 500, 1000, 2000)
JOURNEYS = ('detail_warm', 'detail_cold', 'browse', 'search', 'profile', 'edit')
STAGE_SECONDS = 60
COOLDOWN_SECONDS = 30


async def queue_state(db):
    return dict(await db.fetchrow("""
        SELECT count(*) FILTER (WHERE status = 'pending') AS pending,
               count(*) FILTER (WHERE status = 'running') AS running,
               count(*) FILTER (WHERE status = 'failed') AS failed
        FROM sync_jobs
    """))


async def sql_totals(db):
    rows = await db.fetch(r"""
        SELECT CASE WHEN query ~* '^\s*(insert|update|delete|merge)' THEN 'writes'
                    WHEN query ~* '^\s*select' THEN 'reads' ELSE 'other' END AS kind,
               sum(calls)::bigint AS calls, sum(rows)::bigint AS rows,
               sum(shared_blks_hit)::bigint * current_setting('block_size')::int AS shared_hit_bytes,
               sum(shared_blks_read)::bigint * current_setting('block_size')::int AS shared_read_bytes,
               sum(wal_bytes)::bigint AS wal_bytes
        FROM stress_metrics.pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
        GROUP BY 1
    """)
    return {row['kind']: {key: value for key, value in dict(row).items() if key != 'kind'} for row in rows}


def summarize(stats, users, started, duration, finished, code, before, after, sql, telemetry):
    result = {
        'users': users, 'start_unix': started, 'duration': duration, 'k6_exit': code,
        'drain_seconds': round(max(finished - started - duration, 0), 2),
        'queues_before': before, 'queues_after': after, 'sql': sql, 'telemetry': telemetry,
        'journeys': {},
    }

    def values(metric, journey=None):
        key = f'{metric}{{journey:{journey}}}' if journey else metric
        return stats.get('metrics', {}).get(key, {}).get('values', {})

    successes = 0
    stops = result['stop_reasons'] = []
    for journey in JOURNEYS:
        count = values('journey_started', journey).get('count', 0)
        actual = values('journey_ms', journey)
        # A dropped or interrupted iteration counts as a failure too.
        failures = count - values('journey_failed', journey).get('fails', 0)
        successes += count - failures
        probe = values('first_content_ms', journey)
        browser_errors = values('browser_failed', journey).get('passes', 0)
        result['journeys'][journey] = {
            'attempts': count, 'failures': failures, 'http': actual,
            'first_content': probe, 'browser_failures': browser_errors,
        }
        if not count or failures / count >= .01:
            stops.append(f'{journey}: missing samples or at least 1% failed journeys')
        if not probe.get('count') or browser_errors:
            stops.append(f'{journey}: missing or failed browser samples')
        elif probe['p(95)'] >= 2000:
            stops.append(f'{journey}: first content p95 reached 2 seconds')

    counts = result['journeys']
    cold = counts['detail_cold']['attempts']
    detail_total = cold + counts['detail_warm']['attempts']
    result['cold_share'] = round(cold / detail_total, 5) if detail_total else None
    if users >= 100 and (not detail_total or abs(cold / detail_total - .10) > .01):
        stops.append('first-visit screen detail share outside 9–11%')
    result['successful_journeys_per_second'] = round(successes / (duration + result['drain_seconds']), 2)
    result['cold_completion_ms'] = values('cold_complete_ms')
    if after['pending'] > before['pending'] or after['running'] > before['running'] or after['failed'] > before['failed']:
        stops.append('sync queue did not recover within cooldown')
    if code not in (0, 99):
        stops.append(f'k6 exited unexpectedly ({code})')
    return result


async def verify_local_visibility(state, client, db, fixture):
    """Keep control writes out of the measured stages and the retained seed."""
    media_id = fixture['media'][-2]
    title_url = f'/api/proxy/tracking/title/{media_id}?episodes=false'
    viewers = [{'Cookie': 'token=' + user['token'], 'Origin': FRONTEND, 'Referer': FRONTEND + '/browse'}
               for user in fixture['users'][:2]]
    absent = await client.get('/api/proxy/tracking/title/2147483647', headers=viewers[0])
    assert absent.status_code == 404, absent.status_code

    before = (await client.get(title_url, headers=viewers[0])).raise_for_status().json()
    correction = before['title'] + ' corrected'
    await db.execute("""
        UPDATE media SET title=$2::text, tmdb_data=jsonb_set(tmdb_data, '{title}', to_jsonb($2::text))
        WHERE id=$1
    """, media_id, correction)
    started = time.perf_counter()
    corrected = (await client.get(title_url, headers=viewers[0])).raise_for_status().json()
    assert corrected['title'] == correction
    correction_ms = round((time.perf_counter() - started) * 1000, 1)

    notes = ['Read-model control A', 'Read-model control B']
    writes = await asyncio.gather(*(client.patch(
        f'/api/proxy/tracking/entry/{media_id}', headers=headers, json={'status': 'planning', 'notes': note},
    ) for headers, note in zip(viewers, notes, strict=True)))
    for response, note in zip(writes, notes, strict=True):
        assert response.raise_for_status().json()['notes'] == note
    reads = await asyncio.gather(*(client.get(title_url, headers=headers) for headers in viewers))
    for response, note in zip(reads, notes, strict=True):
        assert response.raise_for_status().json()['entry']['notes'] == note
    result = {'missing_title_status': absent.status_code, 'correction_visible_ms': correction_ms,
              'concurrent_viewer_edits_isolated': True}
    (state / 'read-model-controls.json').write_text(json.dumps(result) + '\n')
    print(json.dumps(result), flush=True)


async def run(state, mode):
    check_environment()
    smoke = mode == '--smoke'
    accounts = state / 'fixture.json'
    fixture = json.loads(accounts.read_text())
    levels, duration, cooldown = ((4,), 40, 5) if smoke else (LEVELS, STAGE_SECONDS, COOLDOWN_SECONDS)
    if mode != '--controls' and len(fixture['users']) <= max(levels):
        raise SystemExit('A dedicated browser account is required in addition to the load accounts.')

    db = await asyncpg.connect(host='127.0.0.1', port=57639, user='anylist_stress', database='anylist_test_stress')
    script = Path(__file__).with_suffix('.js')
    cold_start = 1100
    try:
        async with httpx.AsyncClient(base_url=FRONTEND, trust_env=False, timeout=8) as client:
            if mode == '--controls':
                await verify_local_visibility(state, client, db, fixture)
                return
            prime = Stage(client, db, fixture, 0, 1, duration, 3.5, calibration=True)
            for index in range(12):
                await prime.journey(fixture['users'][0], 'screen', None, hot_index=index)
            for users in levels:
                # The mandatory think time bounds iterations even if network work is free.
                http_pool_size = math.ceil(users * (math.ceil(duration / 3.5) + 1) / 20) + 1
                probe_start = cold_start + http_pool_size
                if probe_start + 32 > 5000:
                    raise RuntimeError('Cold screen fixture pools overlap the edit pool.')
                before = await queue_state(db)
                await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')
                await client.get(BACKEND + '/__stress/metrics')
                summary = state / f'k6-{users}.json'
                started = time.time()
                telemetry = Stage(client, db, fixture, 0, users, duration + cooldown, 3.5)
                telemetry.started = time.perf_counter()
                telemetry.finished = telemetry.started + duration + cooldown
                with (state / f'k6-{users}.log').open('x') as log:
                    process = await asyncio.create_subprocess_exec(
                        os.environ['STRESS_K6'], 'run', '--quiet', '--no-usage-report', str(script),
                        stdout=log, stderr=subprocess.STDOUT, env={
                            **os.environ, 'STRESS_FIXTURE': str(accounts), 'STRESS_VUS': str(users),
                            'STRESS_SECONDS': str(duration), 'STRESS_COLD_START': str(cold_start),
                            'STRESS_PROBE_START': str(probe_start), 'STRESS_K6_SUMMARY': str(summary),
                        },
                    )
                    (state / 'load-pid').write_text(str(process.pid))
                    sampling = asyncio.create_task(telemetry.telemetry())
                    code = await process.wait()
                    finished = time.time()
                    sql = await sql_totals(db)
                    await asyncio.sleep(cooldown)
                    await sampling
                if not summary.exists():
                    raise RuntimeError(f'No k6 summary for {users} users; see {log.name}.')
                result = summarize(json.loads(summary.read_text()), users, started, duration,
                                   finished, code, before, await queue_state(db), sql, telemetry.samples)
                with (state / 'baseline-results.jsonl').open('a') as output:
                    print(json.dumps(result), file=output)
                print(json.dumps({key: value for key, value in result.items() if key not in ('telemetry', 'sql')}), flush=True)
                if result['stop_reasons']:
                    if smoke:
                        raise RuntimeError('The read-model workload smoke failed.')
                    break
                cold_start = probe_start + 32
            if smoke:
                await verify_local_visibility(state, client, db, fixture)
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(run(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else None))
