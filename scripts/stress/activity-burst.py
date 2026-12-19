"""Verify burst publication with real editor calls in the disposable k6 lab."""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

import asyncpg
from fixture import check_environment

_DUE = '(due_on IS NULL OR due_on <= CURRENT_DATE)'
_DATABASE = 'anylist_test_stress'


def cpu_seconds():
    group = Path('/proc/self/cgroup').read_text().split('::', 1)[1].strip()
    stats = (Path('/sys/fs/cgroup') / group.lstrip('/') / 'cpu.stat').read_text()
    return int(dict(line.split() for line in stats.splitlines())['usage_usec']) / 1e6


async def reset_stats(db):
    await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')


async def sql(db):
    rows = await db.fetch(r"""
        WITH classified AS (
            SELECT CASE
                WHEN query LIKE '%activity_burst_queue_probe%' THEN 'probe'
                WHEN query LIKE '%WITH ctx AS MATERIALIZED%' AND query LIKE '%activity_card_backfill%'
                    THEN 'home'
                WHEN query ~* '^\s*(insert into|update|delete from) (tracking_activity|game_activity)[ (]'
                    THEN 'activity_source'
                WHEN query LIKE '%/* activity_publisher */%' OR query LIKE '%activity_card_jobs%' OR query LIKE '%activity_title_sources%'
                    OR query LIKE '%activity_screen_group%' OR query LIKE '%activity_game_group%'
                    OR query LIKE 'INSERT INTO activity_cards%' OR query LIKE 'DELETE FROM activity_cards%'
                    OR (query LIKE 'SELECT media.id, media.media_type,%' AND query LIKE '%FOR SHARE%')
                    THEN 'publication'
                END AS kind, calls, rows, total_exec_time, wal_bytes, shared_blks_hit, shared_blks_read, query, queryid
            FROM stress_metrics.pg_stat_statements
            WHERE toplevel AND dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
        )
        SELECT kind, sum(calls)::bigint AS calls, sum(rows)::bigint AS rows,
            round(sum(total_exec_time)::numeric, 2)::float AS execution_ms, sum(wal_bytes)::bigint AS wal_bytes,
            sum(shared_blks_hit)::bigint AS shared_hits, sum(shared_blks_read)::bigint AS shared_reads,
            jsonb_object_agg(queryid, jsonb_build_object('calls', calls,
                'sql', left(regexp_replace(trim(query), '\s+', ' ', 'g'), 180))) AS statements
        FROM classified WHERE kind IS NOT NULL GROUP BY kind
    """)
    return {row['kind']: {key: json.loads(value) if key == 'statements' else value
                        for key, value in dict(row).items() if key != 'kind'} for row in rows}


async def fixture_for(db, source, writers):
    accounts = source['users']
    if not 0 < writers < len(accounts):
        raise ValueError('The fixture must include all editors and one observer')
    names = [user['username'] for user in accounts[:writers]]
    ids = {row['username']: row['id'] for row in await db.fetch(
        'SELECT id, username FROM users WHERE username = ANY($1::text[])', names)}
    observer_id = await db.fetchval('SELECT id FROM users WHERE username = $1', accounts[-1]['username'])
    movies = [row['id'] for row in await db.fetch("""
        SELECT id FROM media WHERE media_type = 'movie' AND id = ANY($1::int[]) ORDER BY id
    """, source['media'][:24])]
    games = source['games'][-8:]
    actors = [{'token': user['token'], 'id': ids[user['username']], 'movie': movies[i % 8],
               'removed': movies[8 + i % 8], 'game': games[i % 8]} for i, user in enumerate(accounts[:writers])]
    await db.execute("UPDATE user_profiles SET privacy_level = 'public' WHERE user_id = ANY($1::int[])", list(ids.values()))
    await db.execute('INSERT INTO follows (follower_id, following_id) SELECT $1, unnest($2::int[])',
                     observer_id, list(ids.values()))
    if not await db.fetchval("""
        SELECT count(*) = 2 AND bool_and(scanned_id = stop_id) FROM activity_card_backfill
    """):
        for _ in range(30):
            await asyncio.sleep(.2)
            if await db.fetchval("""
                SELECT count(*) = 2 AND bool_and(scanned_id = stop_id) FROM activity_card_backfill
            """):
                break
        else:
            raise RuntimeError('No initial activity publisher backfill')
    return {'actors': actors, 'observer': {'token': accounts[-1]['token']}}


async def verify(db, actors):
    targets = json.dumps([{key: actor[key] for key in ('id', 'movie', 'removed', 'game')} for actor in actors])
    return dict(await db.fetchrow("""
        WITH target AS (
            SELECT * FROM jsonb_to_recordset($1::jsonb) AS t(id integer, movie integer, removed integer, game integer)
        )
        SELECT
            (SELECT count(*) FROM target t JOIN tracked_entries e ON e.user_id=t.id AND e.media_id=t.movie
             WHERE e.status='completed' AND e.manual_score=8) AS saved_movies,
            (SELECT count(*) FROM target t JOIN game_entries e ON e.user_id=t.id AND e.work_id=t.game
             WHERE e.status='playing' AND e.score=8 AND e.total_seconds=3600) AS saved_games,
            (SELECT count(*) FROM target t JOIN activity_cards c ON c.author_id=t.id AND c.subject_id=t.movie
             JOIN tracking_activity a ON a.user_id=t.id AND a.media_id=t.movie
                AND activity_screen_group(a.payload, a.created_at)=c.source_group
             WHERE c.kind='movie' AND c.status=a.status AND c.score=a.score AND c.score=8
                AND c.sort_at=a.created_at) AS projected_movies,
            (SELECT count(*) FROM target t JOIN activity_cards c ON c.author_id=t.id AND c.subject_id=t.game
             JOIN game_activity a ON a.user_id=t.id AND a.work_id=t.game
                AND activity_game_group(a.payload, a.id)=c.source_group
             WHERE c.kind='game' AND c.status=a.status AND c.score=a.score AND c.score=8
                AND c.sort_at=a.created_at AND c.payload -> 'total_seconds'='3600'::jsonb) AS projected_games,
            (SELECT count(*) FROM target t JOIN activity_cards c ON c.author_id=t.id
             WHERE (c.kind='movie' AND c.subject_id IN (t.movie,t.removed)) OR
                 (c.kind='game' AND c.subject_id=t.game)) AS all_target_cards,
            (SELECT count(*) FROM target t JOIN tracked_entries e ON e.user_id=t.id AND e.media_id=t.removed) AS deleted_entries_present,
            (SELECT count(*) FROM target t JOIN tracking_activity a ON a.user_id=t.id AND a.media_id=t.removed) AS deleted_events_present
    """, targets))


def settled_home(observer):
    request = Request('http://127.0.0.1:57641/api/proxy/tracking/home/activity',
                      headers={'Cookie': f'token={observer["token"]}'})
    durations = []
    cards = []
    for _ in range(5):
        started = time.monotonic()
        with urlopen(request, timeout=5) as response:
            cards.append(len(json.load(response)['results']))
        durations.append(round((time.monotonic()-started)*1000, 2))
    return {'cards': cards, 'duration_ms': durations}


async def run(state, writers):
    check_environment()
    db = await asyncpg.connect(host='127.0.0.1', port=57639, user='anylist_stress', database=_DATABASE)
    if await db.fetchval('SELECT current_database()') != _DATABASE:
        raise RuntimeError('Use the disposable stress database')
    try:
        fixture = await fixture_for(db, json.loads((state/'fixture.json').read_text()), writers)
        target = state/'activity-burst-fixture.json'
        target.write_text(json.dumps(fixture))
        target.chmod(0o600)
        summary = state/'activity-burst-k6.json'
        await reset_stats(db)
        idle_start = cpu_seconds()
        await asyncio.sleep(10)
        idle = {'sql': await sql(db), 'cpu_seconds': round(cpu_seconds()-idle_start, 3)}
        await reset_stats(db)
        postgres_log = state/'postgres.log'
        log_position = postgres_log.stat().st_size
        cpu_start = cpu_seconds()
        started = time.time()
        with (state/'activity-burst-k6.log').open('x') as log:
            process = await asyncio.create_subprocess_exec(
                os.environ['STRESS_K6'], 'run', '--quiet', '--no-usage-report', str(Path(__file__).with_suffix('.js')),
                stdout=log, stderr=subprocess.STDOUT, env={**os.environ,
                    'STRESS_BURST_FIXTURE': str(target), 'STRESS_K6_SUMMARY': str(summary)})
            (state/'load-pid').write_text(str(process.pid))
            samples = []
            while True:
                depth = await db.fetchval(f'SELECT /* activity_burst_queue_probe */ count(*) FROM activity_card_jobs WHERE ({_DUE})')
                samples.append({'unix': time.time(), 'due': depth})
                code = process.returncode
                if code is not None and not depth:
                    break
                if time.time() - started > 85:
                    if code is None:
                        process.terminate()
                        await process.wait()
                    raise RuntimeError('Activity burst or backlog recovery exceeded its deadline')
                await asyncio.sleep(.25)
        burst_cpu = cpu_seconds()-cpu_start
        with postgres_log.open(encoding='utf-8', errors='replace') as log:
            log.seek(log_position)
            messages = log.read()
        burst_sql = await sql(db)
        projected = await verify(db, fixture['actors'])
        settled = await asyncio.to_thread(settled_home, fixture['observer'])
        counters = json.loads(summary.read_text())['metrics']

        def metric(name):
            return counters.get(name, {}).get('values', {})

        finished_at = metric('activity_editor_finished_at').get('max', 0) / 1000
        drained_at = next((sample['unix'] for sample in samples if sample['unix'] >= finished_at and not sample['due']), None)
        result = {
            'writers': writers, 'k6_exit': code, 'attempts': metric('activity_edits').get('count', 0),
            'edit_failures': metric('activity_edit_failed').get('passes', 0),
            'edit_ms': metric('activity_edit_ms'), 'home_ms': metric('activity_home_ms'),
            'operation_ms': {name.removeprefix('activity_').removesuffix('_ms'): metric(name) for name in counters
                             if name.startswith('activity_') and name.endswith('_ms')
                             and name not in ('activity_edit_ms', 'activity_home_ms')},
            'home_failures': metric('activity_home_failed').get('passes', 0),
            'home_dropped': metric('dropped_iterations').get('count', 0),
            'editors_finished': metric('activity_editors_finished').get('count', 0),
            'peak_due': max(sample['due'] for sample in samples), 'due_after': samples[-1]['due'],
            'drain_seconds_after_last_edit': round(drained_at-finished_at, 2) if drained_at and finished_at else None,
            'idle': idle, 'burst_cpu_seconds': round(burst_cpu, 3), 'burst_wall_seconds': round(time.time()-started, 2),
            'postgres_lock_waits': len(re.findall(r'LOG: +process \d+ still waiting for ', messages)),
            'postgres_deadlocks': len(re.findall(r'ERROR: +deadlock detected', messages)),
            'sql': burst_sql, 'final': projected, 'settled_home': settled,
        }
        (state/'activity-burst-results.json').write_text(json.dumps({**result, 'queue_samples': samples}, indent=2))
        print(json.dumps({**result, 'sql': {k: {field: value for field, value in stats.items() if field != 'statements'}
                     for k, stats in burst_sql.items()}}), flush=True)
        expected = {
            'saved_movies': writers, 'saved_games': writers, 'projected_movies': writers,
            'projected_games': writers, 'all_target_cards': writers*2,
            'deleted_entries_present': 0, 'deleted_events_present': 0,
        }
        if (
            code or result['attempts'] != 8 * writers or result['editors_finished'] != writers
            or result['edit_failures'] or result['home_failures'] or result['home_dropped']
            or result['postgres_deadlocks'] or not result['home_ms'].get('count')
            or result['drain_seconds_after_last_edit'] is None
            or not all(settled['cards'])
            or projected != expected
        ):
            raise RuntimeError('Burst did not preserve the expected editor and activity state')
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(run(Path(sys.argv[1]), int(sys.argv[2])))
