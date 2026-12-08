"""Run the pinned read-model comparison staircase inside the existing stress lab."""

import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from itertools import pairwise
from pathlib import Path
from statistics import median, quantiles

import asyncpg
import httpx
from fixture import check_environment
from load import BACKEND, FRONTEND, Stage

LEVELS = (1, 100, 200, 500, 1000, 2000)
JOURNEYS = ('detail_warm', 'detail_cold', 'browse', 'search', 'profile', 'edit')
REPRESENTATIVE_JOURNEYS = ('detail_warm', 'browse', 'profile', 'profile_overview')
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


def summarize(stats, users, started, duration, finished, code, before, after, sql, telemetry, *, sync=None, warm=None):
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
    for journey in REPRESENTATIVE_JOURNEYS if sync is not None else JOURNEYS:
        count = values('journey_started', journey).get('count', 0)
        actual = values('journey_ms', journey)
        # A dropped or interrupted iteration counts as a failure too.
        failures = count - values('journey_failed', journey).get('fails', 0)
        successes += count - failures
        probe = values('first_content_ms', journey)
        browser_errors = values('browser_failed', journey).get('passes', 0)
        if warm is not None:
            samples = [row for row in warm if row['journey'] == journey]
            times = [row['ms'] for row in samples if 'ms' in row]
            browser_errors = len(samples) - len(times)
            probe = {'count': len(times)}
            if len(times) >= 2:
                probe.update(med=median(times), max=max(times), **{'p(95)': quantiles(times, n=100, method='inclusive')[94]})
        result['journeys'][journey] = {
            'attempts': count, 'failures': failures, 'http': actual,
            'first_content': probe, 'browser_failures': browser_errors,
        }
        if os.getenv('STRESS_REQUEST_LEDGER_ARM'):
            result['journeys'][journey]['http_requests'] = values('journey_requests', journey).get('count', 0)
            result['journeys'][journey]['response_characters'] = values('journey_response_characters', journey).get('count', 0)
        if not count or failures / count >= .01:
            stops.append(f'{journey}: missing samples or at least 1% failed journeys')
        if probe.get('count', 0) < (5 if warm is not None else 1) or browser_errors:
            stops.append(f'{journey}: missing or failed browser samples')
        elif probe['p(95)'] >= 2000:
            stops.append(f'{journey}: first content p95 reached 2 seconds')

    counts = result['journeys']
    cold = counts.get('detail_cold', {}).get('attempts', 0)
    detail_total = cold + counts['detail_warm']['attempts']
    result['cold_share'] = round(cold / detail_total, 5) if detail_total else None
    if sync is None and users >= 100 and (not detail_total or abs(cold / detail_total - .10) > .01):
        stops.append('first-visit screen detail share outside 9–11%')
    if sync is not None:
        result['sync_overlap'] = sync
        http_finished = values('representative_http_finished_ms').get('max')
        if http_finished is None:
            stops.append('missing representative HTTP completion time')
        else:
            result['drain_seconds'] = round(max(0, http_finished / 1000 - duration), 2)
        started_journeys = sum(values['attempts'] for values in counts.values())
        if started_journeys:
            result['mix'] = {
                'list_profile': (counts['profile']['attempts'] + counts['profile_overview']['attempts']) / started_journeys,
                'detail': counts['detail_warm']['attempts'] / started_journeys,
                'browse': counts['browse']['attempts'] / started_journeys,
            }
            if any(abs(actual - expected) > .03 for actual, expected in zip(result['mix'].values(), (.4, .4, .2))):
                stops.append('representative journey mix outside three percentage points')
        if sync['sample_share_at_target'] < .8:
            stops.append('actual concurrent sync below target for more than 20% of sampled time')
        if sync['admission_failures'] or sync['failed'] or sync['unsettled']:
            stops.append('representative sync failed admission, execution or cooldown')
    result['successful_journeys_per_second'] = round(successes / (duration + result['drain_seconds']), 2)
    result['cold_completion_ms'] = values('cold_complete_ms')
    if os.getenv('STRESS_REQUEST_LEDGER_ARM'):
        result['received_bytes'] = values('data_received').get('count', 0)
    if after['pending'] > before['pending'] or after['running'] > before['running'] or after['failed'] > before['failed']:
        stops.append('sync queue did not recover within cooldown')
    if code not in (0, 99):
        stops.append(f'k6 exited unexpectedly ({code})')
    return result


def sync_target(users):
    return max(1, (users + 10) // 20)


async def keep_syncs_running(stage, accounts, in_flight_limit):
    """Keep normal user syncs in flight and sample work after server admission."""
    async with asyncpg.create_pool(host='127.0.0.1', port=57639, user='anylist_stress',
                                  database='anylist_test_stress', min_size=2, max_size=2) as db:
        active = {}
        submissions = []
        failures = 0
        turn = 0
        status_sql = 'SELECT id, user_id, status FROM sync_jobs WHERE id=ANY($1::int[])'

        async def submit(user):
            response = await stage.api(user, 'representative_sync', f'/sync/connection/{user["connection"]}?full=true',
                                       method='POST', verify=lambda r: bool(r.json().get('job_id')))
            return response.json()['job_id'] if response else None

        async def sample():
            samples = []
            while time.perf_counter() < stage.started + stage.duration:
                now = time.perf_counter()
                rows = await db.fetch(status_sql, stage.sync_started_ids)
                samples.append({'elapsed': round(now - stage.started, 3),
                    'running': len({row['user_id'] for row in rows if row['status'] == 'running'}),
                    'queued': len({row['user_id'] for row in rows if row['status'] == 'pending'})})
                await asyncio.sleep(max(.05, .25 - (time.perf_counter() - now)))
            return samples

        sampling = asyncio.create_task(sample())
        while time.perf_counter() < stage.started + stage.duration:
            now = time.perf_counter()
            rows = await db.fetch(status_sql, list(active.values())) if active else []
            finished = {row['id'] for row in rows if row['status'] not in ('running', 'pending')}
            active = {user: job for user, job in active.items() if job not in finished}
            due = []
            while len(active) + len(due) < in_flight_limit:
                user = accounts[turn % len(accounts)]
                turn += 1
                if user['username'] not in active:
                    due.append(user)
                    submissions.append(user['username'])
            for user, job in zip(due, await asyncio.gather(*(submit(user) for user in due)), strict=True):
                if job is None:
                    failures += 1
                else:
                    active[user['username']] = job
                    stage.sync_started_ids.append(job)
            # Refill promptly between admissions. The separate sampler still
            # measures actual execution on its fixed 250 ms cadence.
            await asyncio.sleep(max(.05, .10 - (time.perf_counter() - now)))
        return await sampling, failures, submissions


async def sync_overlap(db, task, jobs, target, duration):
    samples, failures, submissions = await task
    rows = await db.fetch("""SELECT status, count(*)::int AS jobs,
        coalesce(sum(processed_items), 0)::int AS items,
        count(*) FILTER (WHERE errors>0 OR coalesce((stats->>'errors')::int,0)>0)::int AS errors
        FROM sync_jobs WHERE id=ANY($1::int[]) GROUP BY status""", jobs)
    statuses = {row['status']: row['jobs'] for row in rows}
    complete_samples = {int(sample['elapsed'] * 4): sample for sample in samples if 5 <= sample['elapsed'] < duration}
    expected_samples = (duration - 5) * 4
    overlap = sum(sample['running'] >= target for sample in complete_samples.values()) / expected_samples
    boundaries = [5, *(sample['elapsed'] for sample in complete_samples.values()), duration]
    return {'users_target': target, 'sample_share_at_target': round(overlap, 4),
            'sample_coverage': round(len(complete_samples) / expected_samples, 4),
            'longest_sample_gap_s': round(max(b - a for a, b in pairwise(boundaries)), 3),
            'processed_items': sum(row['items'] for row in rows), 'submission_order': submissions,
            'admission_failures': failures, 'admitted': len(jobs), 'completed': statuses.get('completed', 0),
            'failed': statuses.get('failed', 0) + statuses.get('cancelled', 0) + sum(row['errors'] for row in rows),
            'unsettled': statuses.get('pending', 0) + statuses.get('running', 0), 'samples': samples}


async def representative_measurements(stage, task, target, cooldown):
    db = await asyncpg.connect(host='127.0.0.1', port=57639, user='anylist_stress', database='anylist_test_stress')
    try:
        measured_end = stage.started + stage.duration
        await asyncio.sleep(max(0, measured_end - time.perf_counter()))
        sql = await sql_totals(db)
        await asyncio.sleep(max(0, measured_end + cooldown - time.perf_counter()))
        queues = await queue_state(db)
        sync = await sync_overlap(db, task, stage.sync_started_ids, target, stage.duration)
        return sql, queues, sync
    finally:
        await db.close()


async def warm_browser_probe(state, users, accounts, started, duration):
    results = state / f'warm-browser-{users}.jsonl'
    script = Path(__file__).with_name('read-model-warm-browser.mjs')
    with results.open('x') as output, results.with_suffix('.log').open('x') as log:
        process = await asyncio.create_subprocess_exec(
            'node', str(script), str(accounts), str(round(started * 1000)), str(duration),
            stdout=output, stderr=log,
        )
        try:
            code = await asyncio.wait_for(process.wait(), duration + 15)
        except TimeoutError:
            process.kill()
            await process.wait()
            code = -1
    return [json.loads(line) for line in results.read_text().splitlines()], code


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


async def home_queue(db):
    queue = await queue_state(db)
    if await db.fetchval("SELECT to_regclass('activity_card_jobs') IS NOT NULL"):
        queue['activity_due'] = await db.fetchval("""
            SELECT count(*) FROM activity_card_jobs WHERE due_on IS NULL OR due_on <= CURRENT_DATE
        """)
    return queue


async def seed_home(db, fixture):
    authors = [user['username'] for user in fixture['users'][:12]]
    await db.execute("""
        UPDATE user_profiles p SET privacy_level = 'public'
        FROM users u WHERE u.id = p.user_id AND u.username = ANY($1::text[])
    """, authors)
    await db.execute("""
        INSERT INTO follows (follower_id, following_id)
        SELECT viewer.id, author.id FROM users viewer CROSS JOIN users author
        WHERE viewer.username LIKE 'stress-%' AND author.username = ANY($1::text[])
            AND viewer.id <> author.id
        ON CONFLICT DO NOTHING
    """, authors)
    await db.execute("""
        INSERT INTO tracking_activity (user_id, media_id, status, payload, created_at)
        SELECT u.id, m.id, 'completed', jsonb_build_object('status_changed', true),
            timestamp '2026-01-01' + m.n * INTERVAL '1 day' + u.id * INTERVAL '1 minute'
        FROM users u CROSS JOIN unnest($2::int[]) WITH ORDINALITY AS m(id, n)
        WHERE u.username = ANY($1::text[])
    """, authors, fixture['media'][:40])
    await db.execute("""
        INSERT INTO game_entries (user_id, work_id, status)
        SELECT u.id, g.id, 'planning' FROM users u CROSS JOIN unnest($2::int[]) AS g(id)
        WHERE u.username = ANY($1::text[])
        ON CONFLICT (user_id, work_id) DO NOTHING
    """, authors, fixture['games'][:40])
    await db.execute("""
        INSERT INTO game_activity (user_id, work_id, status, payload, created_at)
        SELECT u.id, g.id, 'playing', jsonb_build_object('status_changed', true),
            timestamp '2026-01-01' + g.n * INTERVAL '1 day' + u.id * INTERVAL '1 minute'
        FROM users u CROSS JOIN unnest($2::int[]) WITH ORDINALITY AS g(id, n)
        WHERE u.username = ANY($1::text[])
    """, authors, fixture['games'][:40])


async def verify_home_cards(client, user, candidate):
    headers = {'Cookie': 'token=' + user['token'], 'Origin': FRONTEND, 'Referer': FRONTEND + '/home'}

    def display_fields(rows, *, local_identity=True):
        display = []
        for row in rows:
            media, payload = row['media'], row['payload']
            identity = [row['key'], row['created_at'], media['id']] if local_identity else []
            display.append([*identity, row['status'], row['score'],
                            [media.get(field) for field in ('type', 'title', 'poster', 'game_class')],
                            [payload.get(field) for field in ('status_changed', 'finished_seasons', 'completion_seconds')],
                            row.get('rating_breakdown')])
        return display

    def fingerprint(rows):
        display = display_fields(rows, local_identity=False)
        canonical = json.dumps(display, sort_keys=True, separators=(',', ':'))
        return {'cards': len(display), 'sha256': hashlib.sha256(canonical.encode()).hexdigest()}

    checks, reference = {}, []
    for domain, path, query in (
        ('screen', '/tracking/activity', 'screen=true&games=false'),
        ('game', '/tracking/games/activity', 'screen=false&games=true'),
    ):
        legacy = (await client.get('/api/proxy' + path, headers=headers)).raise_for_status().json()['results']
        ordered = sorted(legacy, key=lambda row: (row['created_at'], row['key']), reverse=True)
        reference.extend(ordered)
        checks[domain] = fingerprint(ordered)
        if not ordered:
            raise RuntimeError(f'Home fixture lacks {domain} activity')
        if candidate:
            response = await client.get('/api/proxy/tracking/home/activity?' + query, headers=headers)
            payload = response.raise_for_status().json()
            if payload['unavailable'] or display_fields(payload['results']) != display_fields(ordered):
                raise RuntimeError(f'Prepared {domain} activity differs from its ordered reference')
    page = (await client.get('/home', headers=headers)).raise_for_status().text
    seed = re.search(r'<script[^>]+id="home-activity-data"[^>]*>(.*?)</script>', page, re.DOTALL)
    if not seed:
        raise RuntimeError('Home did not render its activity seed')
    shown = json.loads(seed[1])
    expected = sorted(reference, key=lambda row: (row['created_at'], row['key']), reverse=True)[:60]
    if display_fields(shown) != display_fields(expected):
        mismatch = next((pair for pair in zip(display_fields(shown), display_fields(expected))
                         if pair[0] != pair[1]), None)
        raise RuntimeError(f'Home differed from merged legacy activity ({len(shown)} vs {len(expected)} cards): {mismatch}')
    checks['mixed'] = fingerprint(shown)
    return checks


async def home_sql(db):
    rows = await db.fetch("""
        WITH classified AS (
            SELECT CASE
                WHEN query LIKE '%WITH ctx AS MATERIALIZED%' AND query LIKE '%activity_card_backfill%'
                    THEN 'shared_feed'
                WHEN query LIKE 'SELECT tracking_activity.id,%' AND query LIKE '%follows.follower_id%'
                    THEN 'legacy_screen'
                WHEN query LIKE 'SELECT game_activity.id,%' AND query LIKE '%follows.follower_id%'
                    THEN 'legacy_game'
                WHEN query LIKE '%activity_card_jobs%' OR query LIKE '%activity_title_sources%'
                    OR query LIKE '%activity_screen_group%' OR query LIKE '%activity_game_group%'
                    OR query LIKE 'INSERT INTO activity_cards%' OR query LIKE 'DELETE FROM activity_cards%'
                    THEN 'publication'
                END AS kind, calls, rows, total_exec_time, wal_bytes
            FROM stress_metrics.pg_stat_statements
            WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
        )
        SELECT kind, sum(calls)::bigint AS calls, sum(rows)::bigint AS rows,
            round(sum(total_exec_time)::numeric, 2)::float AS execution_ms, sum(wal_bytes)::bigint AS wal_bytes
        FROM classified WHERE kind IS NOT NULL GROUP BY kind
    """)
    return {row['kind']: {key: value for key, value in dict(row).items() if key != 'kind'} for row in rows}


async def run_home(state, client, db, fixture, *, parity_only=False):
    """Measure production-built Home at one arrival/viewer/second during real editor writes and imports."""
    users = int(os.getenv('STRESS_HOME_VIEWERS', '16'))
    duration, cooldown = 30, 20
    if not 0 < users < len(fixture['users']):
        raise ValueError('Home needs load accounts and a dedicated browser account')
    await seed_home(db, fixture)
    for _ in range(90):
        if not (await home_queue(db)).get('activity_due'):
            break
        await asyncio.sleep(1)
    else:
        raise RuntimeError('The fixture activity backlog did not settle')

    before = await home_queue(db)
    await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')
    route_cards = await verify_home_cards(client, fixture['users'][-1], 'activity_due' in before)
    parity_sql = await home_sql(db)
    if 'activity_due' in before and (
        parity_sql.get('shared_feed', {}).get('calls') != 3
        or any(parity_sql.get(f'legacy_{domain}', {}).get('calls') != 1 for domain in ('screen', 'game'))
    ):
        raise RuntimeError('The parity probe reached the legacy fallback')
    parity = {'route_cards': route_cards, 'activity_sql': parity_sql}
    (state / 'home-activity-parity.json').write_text(json.dumps(parity))
    if parity_only:
        print(json.dumps(parity), flush=True)
        return
    edit_ids = await db.fetch("""
        SELECT id FROM media WHERE media_type = 'movie' AND id = ANY($1::int[]) ORDER BY id LIMIT 20
    """, fixture['media'][200:240])
    await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')
    summary = state / 'k6-home.json'
    stage = Stage(client, db, fixture, 0, users, duration + cooldown, 3.5)
    stage.started = time.perf_counter()
    stage.finished = stage.started + duration + cooldown

    async def writes():
        await asyncio.sleep(2)
        connected = [user for user in fixture['users'][:12] if user['connection']]
        await asyncio.gather(*(stage.start_sync(user) for user in connected[:2]))
        user = fixture['users'][1]
        completed = 0
        for row in edit_ids:
            step = time.perf_counter()
            response = await client.patch(f'/api/proxy/tracking/entry/{row["id"]}',
                json={'status': 'completed', 'manual_score': 8},
                headers={'Cookie': 'token=' + user['token'], 'Origin': FRONTEND, 'Referer': FRONTEND + '/home'})
            completed += response.status_code == 200 and response.json().get('status') == 'completed'
            await asyncio.sleep(max(0, 1 - (time.perf_counter() - step)))
        return completed

    with (state / 'k6-home.log').open('x') as log:
        process = await asyncio.create_subprocess_exec(
            os.environ['STRESS_K6'], 'run', '--quiet', '--no-usage-report', str(Path(__file__).with_suffix('.js')),
            stdout=log, stderr=subprocess.STDOUT, env={
                **os.environ, 'STRESS_FIXTURE': str(state / 'fixture.json'), 'STRESS_VUS': str(users),
                'STRESS_SECONDS': str(duration), 'STRESS_K6_SUMMARY': str(summary), 'STRESS_HOME_ACTIVITY': '1',
            },
        )
        (state / 'load-pid').write_text(str(process.pid))
        code, committed, _ = await asyncio.gather(process.wait(), writes(), stage.telemetry())
    sql = await sql_totals(db)
    activity_sql = await home_sql(db)
    after = await home_queue(db)
    imports = await db.fetch("SELECT status, total_items FROM sync_jobs WHERE id = ANY($1::int[])",
                             stage.sync_started_ids)
    metrics = json.loads(summary.read_text())['metrics']
    def read(key):
        return metrics.get(key, {}).get('values', {})
    attempts = read('journey_started{journey:home}').get('count', 0)
    failed = read('journey_failed{journey:home}').get('passes', 0)
    dropped = read('dropped_iterations').get('count', 0)
    probe_completion = read('first_content_ms{journey:home}')
    content = read('home_visible_activity_ms')
    browser_failures = read('browser_failed{journey:home}').get('passes', 0)
    result = {
        'viewers': users, 'offered_per_second': users, 'attempts': attempts, 'failed': failed, 'dropped': dropped,
        'successful_per_second': (attempts - failed) / duration, 'k6_exit': code,
        'home_http_ms': read('journey_ms{journey:home}'), 'first_content_ms': content,
        'probe_completion_ms': probe_completion,
        'browser_failures': browser_failures, 'editor_commits': committed,
        'imports': [dict(row) for row in imports], 'queue_before': before, 'queue_after': after,
        'route_cards': route_cards, 'activity_sql': activity_sql,
        'browser_navigation_ms': {key: read(key) for key in metrics
                                  if key.startswith('home_') and key.endswith('_ms')},
        'meets_one_second_target': content.get('p(95)', float('inf')) < 1000,
        'usable': ((failed + dropped) / (duration * users) < .01 and not browser_failures and
                   content.get('count') == probe_completion.get('count') and
                   content.get('p(95)', float('inf')) < 2000 and after == before and code == 0),
    }
    (state / 'home-activity-results.json').write_text(json.dumps({**result, 'sql': sql, 'telemetry': stage.samples}))
    print(json.dumps(result), flush=True)


async def run(state, mode):
    check_environment()
    smoke = mode == '--smoke'
    representative = os.getenv('STRESS_REPRESENTATIVE') == '1'
    reserve = os.getenv('STRESS_REPRESENTATIVE_RESERVE') == '1'
    sync_slots = int(os.environ.get('SYNC_CONCURRENCY', '1'))
    if representative and (mode or os.getenv('STRESS_REQUEST_LEDGER_ARM') not in ('reference', 'candidate')):
        raise SystemExit('Use the representative workload with a paired request-ledger arm and explicit capacity levels.')
    accounts = state / 'fixture.json'
    fixture = json.loads(accounts.read_text())
    levels, duration, cooldown = ((4,), 40, 5) if smoke else (LEVELS, STAGE_SECONDS, COOLDOWN_SECONDS)
    if requested := os.getenv('STRESS_CAPACITY_LEVELS'):
        levels = tuple(map(int, requested.split(',')))
        if smoke or not levels or tuple(sorted(set(levels))) != levels or levels[0] < 1:
            raise SystemExit('Capacity levels must be a positive, strictly increasing list outside smoke mode.')
    if representative and (not requested or sync_target(max(levels)) > sync_slots):
        raise SystemExit('Set representative levels that fit the explicitly configured sync slots.')
    if reserve and (not representative or any(sync_target(users) != sync_slots for users in levels)):
        raise SystemExit('A sync reserve requires representative levels whose target equals the configured slots.')
    if representative and not Path(os.getenv('STRESS_PLAYWRIGHT_MANIFEST', '')).is_file():
        raise SystemExit('Set STRESS_PLAYWRIGHT_MANIFEST to the absolute package.json path for the pinned Playwright tool.')
    if mode not in ('--controls', '--home-activity', '--home-activity-parity') and len(fixture['users']) <= max(levels):
        raise SystemExit('A dedicated browser account is required in addition to the load accounts.')

    db = await asyncpg.connect(host='127.0.0.1', port=57639, user='anylist_stress', database='anylist_test_stress')
    script = Path(__file__).with_suffix('.js')
    cold_start = 1100
    try:
        async with httpx.AsyncClient(base_url=FRONTEND, trust_env=False, timeout=8) as client:
            if mode in ('--home-activity', '--home-activity-parity'):
                await run_home(state, client, db, fixture, parity_only=mode == '--home-activity-parity')
                return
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
                cohort = [user for user in fixture['users'][:users] if user['connection']] if representative else []
                target = sync_target(users)
                in_flight_limit = target * (2 if reserve else 1)
                if representative and len(cohort) < in_flight_limit:
                    raise RuntimeError('The fixture has fewer active connected accounts than the sync driver needs.')
                await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')
                await client.get(BACKEND + '/__stress/metrics')
                summary = state / f'k6-{users}.json'
                started = time.time()
                telemetry = Stage(client, db, fixture, 0, users, duration + cooldown, 3.5)
                telemetry.started = time.perf_counter()
                telemetry.finished = telemetry.started + duration + cooldown
                measurements = None
                warm_probe = None
                if representative:
                    sync_stage = Stage(client, db, fixture, 0, users, duration, 3.5)
                    sync_stage.started = telemetry.started
                    sync_task = asyncio.create_task(keep_syncs_running(sync_stage, cohort, in_flight_limit))
                    measurements = asyncio.create_task(representative_measurements(sync_stage, sync_task, target, cooldown))
                with (state / f'k6-{users}.log').open('x') as log:
                    process = await asyncio.create_subprocess_exec(
                        os.environ['STRESS_K6'], 'run', '--quiet', '--no-usage-report', str(script),
                        stdout=log, stderr=subprocess.STDOUT, env={
                            **os.environ, 'STRESS_FIXTURE': str(accounts), 'STRESS_VUS': str(users),
                            'STRESS_SECONDS': str(duration), 'STRESS_COLD_START': str(cold_start),
                            'STRESS_STAGE_UNIX_MS': str(round(started * 1000)),
                            'STRESS_PROBE_START': str(probe_start), 'STRESS_K6_SUMMARY': str(summary),
                        },
                    )
                    (state / 'load-pid').write_text(str(process.pid))
                    sampling = asyncio.create_task(telemetry.telemetry())
                    if representative:
                        warm_probe = asyncio.create_task(warm_browser_probe(state, users, accounts, started, duration))
                    code = await process.wait()
                    finished = time.time()
                    if measurements:
                        sql, queues, overlap = await measurements
                    else:
                        sql = await sql_totals(db)
                        await asyncio.sleep(cooldown)
                        await sampling
                        queues, overlap = await queue_state(db), None
                    await sampling
                if not summary.exists():
                    raise RuntimeError(f'No k6 summary for {users} users; see {log.name}.')
                warm, browser_code = await warm_probe if warm_probe else (None, 0)
                result = summarize(json.loads(summary.read_text()), users, started, duration,
                                   finished, code, before, queues, sql, telemetry.samples, sync=overlap, warm=warm)
                if browser_code:
                    result['stop_reasons'].append(f'Warm browser exited unexpectedly ({browser_code})')
                if overlap:
                    overlap['in_flight_limit'] = in_flight_limit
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
