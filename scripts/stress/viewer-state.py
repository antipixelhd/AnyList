"""Replay a bounded private viewer journey against the isolated production build."""

import asyncio
import gzip
import json
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import asyncpg
import httpx
from fixture import TITLE_BASE, check_environment
from load import BACKEND, FRONTEND, percentiles
from viewer_state_components import compare, save


async def counters(db):
    rows = await db.fetch(r"""
        SELECT queryid::text, calls, rows, total_exec_time, shared_blks_hit, shared_blks_read, wal_bytes,
            regexp_replace(query, '\s+', ' ', 'g') AS query
        FROM stress_metrics.pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
        ORDER BY calls DESC
    """)
    return [dict(row, wal_bytes=int(row['wal_bytes'])) for row in rows]


class Replay:
    def __init__(self, client, fixture):
        self.client = client
        self.fixture = fixture
        self.times = defaultdict(list)
        self.calls = Counter()
        self.payload = Counter()
        self.compressed = Counter()
        self.failures = Counter()

    async def get(self, user, label, path, verify, *, api=False):
        auth = {'Authorization': f'Bearer {user["token"]}'} if api else {'Cookie': f'token={user["token"]}'}
        url = (BACKEND if api else FRONTEND) + path
        started = time.perf_counter()
        self.calls[label] += 1
        try:
            response = await self.client.get(url, headers=auth)
            if not response.is_success or not verify(response):
                raise ValueError(f'{response.status_code} or wrong content')
        except (httpx.HTTPError, ValueError, KeyError) as error:
            self.failures[f'{label}: {error}'] += 1
            return False
        finally:
            self.times[label].append(time.perf_counter()-started)
        self.payload[label] += len(response.content)
        self.compressed[label] += len(gzip.compress(response.content, compresslevel=6))
        return True

    async def journey(self, user, turn):
        title_index = (0, 4, 5, 0)[turn % 4]
        media_id = self.fixture['media'][title_index]
        title = f'Stress Atlas {TITLE_BASE + title_index}'.encode()
        username = user['username']
        path = f'/user/{username}/movies'
        proxy = '/api/proxy/tracking'
        requests = [
            ('detail', f'/title/{media_id}', lambda r: title in r.content),
            ('list', path, lambda r: b'data-list-title-label>Stress Atlas ' in r.content),
            ('browse_shell', '/browse?type=movie&sort=popular', lambda r: b'data-browse-region' in r.content),
            ('browse', proxy+'/browse?media_type=movie&region=US&sort=popular',
             lambda r: bool(r.json().get('results'))),
            ('return_detail', f'/title/{media_id}', lambda r: title in r.content),
        ]
        if turn % 2:
            requests.append(('editor', f'{proxy}/editor/{media_id}', lambda r: r.json()['id'] == media_id))
        started = time.perf_counter()
        results = [await self.get(user, label, route, verify) for label, route, verify in requests]
        self.times['journey'].append(time.perf_counter()-started)
        return all(results)

    def summary(self):
        return {
            'calls': self.calls, 'errors': self.failures, 'bytes': self.payload, 'gzip_bytes': self.compressed,
            'latency_seconds': {name: percentiles(values) for name, values in self.times.items()},
        }


async def sample(client, db, fixture, width, count, state):
    replay = Replay(client, fixture)
    await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')
    low, large = (fixture['users'][i] for i in (0, 1))
    before = (await client.get(BACKEND+'/__stress/metrics')).raise_for_status().json()
    async def reader_metrics():
        return [(await client.get(reader['origin']+'/__stress/metrics')).raise_for_status().json()
                for reader in before.get('read_workers', [])]
    reader_before = await reader_metrics()
    start = time.monotonic()
    successes = 0
    for batch in range(count):
        users = [low if batch % 2 == 0 else large, *fixture['users'][2:width+1]]
        successes += sum(await asyncio.gather(*(replay.journey(user, batch) for user in users)))
        if batch + 1 < count:
            await asyncio.sleep(.8)
    elapsed = time.monotonic()-start
    after = (await client.get(BACKEND+'/__stress/metrics')).raise_for_status().json()
    reader_after = await reader_metrics()
    routes = {route: count-before['routes'].get(route, 0) for route, count in after['routes'].items()
              if count != before['routes'].get(route, 0)}
    providers = {name: count-before['providers'].get(name, 0) for name, count in after['providers'].items()
                 if count != before['providers'].get(name, 0)}
    def attribution(first, last):
        return {name: round(total-first['sql'].get(name, 0), 3) for name, total in last['sql'].items()
                if name.startswith(('origin:', 'origin_ms:', 'notification_table:', 'notification_hydration:', 'viewer_context_revision_'))}
    result = {**replay.summary(), 'users': width, 'rounds': count, 'elapsed_seconds': round(elapsed, 3),
              'successes': successes, 'successful_journeys_per_second': round(successes/elapsed, 3),
              'upstream_routes': routes, 'provider_requests': providers,
              'primary_sql_attribution': attribution(before, after),
              'reader_sql_attribution': [attribution(a, b) for a, b in zip(reader_before, reader_after, strict=True)],
              'sql': await counters(db)}
    (state / f'viewer-state-http-{width}.json').write_text(json.dumps(result, indent=2))
    print(json.dumps({key: value for key, value in result.items()
                      if key not in ('sql', 'primary_sql_attribution', 'reader_sql_attribution')}), flush=True)
    if successes != width * count:
        raise RuntimeError('One or more viewer-state journeys failed')


async def inspect_selective(client, db, fixture, state):
    report = {}
    for offset in (0, 1):
        replay = Replay(client, fixture)
        user = fixture['users'][offset]
        username = user['username']
        media_id = fixture['media'][0]
        paths = {
            'session': '/auth/me',
            'context': '/auth/page-context',
            'context_without_notifications': '/auth/page-context?include_notifications=false',
            'connections': '/auth/connections',
            'library': f'/tracking/library/{media_id}',
            'editor': f'/tracking/editor/{media_id}',
            'detail': f'/tracking/title/{media_id}?episodes=false',
            'favorites': f'/tracking/people/{username}/favorites',
            'social': f'/tracking/people/{username}/social',
            'list_window': f'/tracking/profile/{username}/movie/list?limit=36',
            'browse': '/tracking/browse?media_type=movie&region=US&sort=popular',
        }
        account = report['large' if offset else 'typical'] = {}
        for label, path in paths.items():
            await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')
            for _ in range(4):
                if not await replay.get(user, label, path, lambda r: r.json() is not None, api=True):
                    raise RuntimeError(json.dumps(replay.failures))
            account[label] = {'sql': await counters(db), 'gzip_bytes': replay.compressed[label] / replay.calls[label],
                              'bytes': replay.payload[label] / replay.calls[label],
                              'latency_seconds': percentiles(replay.times[label])}
    (state / 'viewer-state-selective.json').write_text(json.dumps(report, indent=2))


async def notification_navigation(client, fixture, state):
    """Compare real page-context calls with per-viewer reuse of the first unchanged feed."""
    users = fixture['users'][:12]
    routes = {
        'always_full': ('', '', '', ''),
        'retained_feed': ('', '?include_notifications=false', '?include_notifications=false', '?include_notifications=false'),
    }

    async def metrics():
        return (await client.get(BACKEND+'/__stress/metrics')).raise_for_status().json()['sql']

    report = {}
    for label, sequence in routes.items():
        headers = [{'Authorization': f"Bearer {user['token']}"} for user in users]
        before = await metrics()
        samples, retained = [], [None]*len(users)
        transferred = 0
        for path in sequence:
            async def visit(header, path=path, samples=samples):
                started = time.perf_counter()
                response = (await client.get(BACKEND+'/auth/page-context'+path, headers=header)).raise_for_status()
                samples.append(time.perf_counter()-started)
                return response.json(), len(gzip.compress(response.content, compresslevel=6))
            for index, (body, size) in enumerate(await asyncio.gather(*(visit(header) for header in headers))):
                if body['notifications'] is not None:
                    retained[index] = body['notifications']
                assert retained[index] is not None
                transferred += size
        after = await metrics()
        relevant = {name: after.get(name, 0)-before.get(name, 0) for name in (
            'origin:http:GET /auth/page-context', 'notification_table:http:GET /auth/page-context',
            'notification_hydration:http:GET /auth/page-context')}
        report[label] = {'requests': len(samples), 'seconds': percentiles(samples), 'gzip_bytes': transferred,
                         'request_sql': relevant, 'retained': retained}
    for account, other in zip(report['always_full'].pop('retained'), report['retained_feed'].pop('retained'), strict=True):
        assert account == other, 'An intervening notification change invalidated this reuse sample'
    (state/'viewer-state-notification-navigation.json').write_text(json.dumps(report, indent=2))


async def seed_notification_cases(db, fixture):
    """Include a live prompt, failed and recovered sync, and current import in both arms."""
    identifiers = [user['username'] for user in fixture['users'][:5]]
    await db.execute("""
        INSERT INTO tracking_reviews (user_id, media_id, kind, state, priority, message)
        SELECT id, $2, 'rating_needed', 'pending', 'low', 'Fixture rating prompt'
        FROM users WHERE username = $1
        """, identifiers[1], fixture['media'][0])
    await db.execute("""
        INSERT INTO sync_jobs (user_id, source, status, error_message, updated_at)
        SELECT id, 'trakt', 'failed', '401 Unauthorized', now() - interval '1 minute'
        FROM users WHERE username = ANY($1::text[])
        """, [identifiers[2], identifiers[4]])
    await db.execute("""
        INSERT INTO sync_jobs (user_id, source, status)
        SELECT id, 'trakt', 'completed' FROM users WHERE username = $1
        """, identifiers[4])
    await db.execute("""
        INSERT INTO netflix_import_sessions (id, user_id, status, expires_at)
        SELECT 'viewer-journey-draft', id, 'review', now() + interval '1 day'
        FROM users WHERE username = $1
        """, identifiers[3])


async def verify_notification_cases(client, fixture):
    for user, kinds in zip(fixture['users'][:5],
                           ([], ['rating_needed'], ['connection_failure'], ['import_ready'], []), strict=True):
        auth = {'Authorization': f"Bearer {user['token']}"}
        context = (await client.get(BACKEND+'/auth/page-context', headers=auth)).raise_for_status().json()
        feed = (await client.get(BACKEND+'/tracking/notifications', headers=auth)).raise_for_status().json()
        assert context['notifications'] == feed
        assert [event['kind'] for event in feed['results']] == kinds, feed


async def compare_context_delivery(client, fixture, state):
    results = {}
    for label, user in zip(('typical', 'large'), fixture['users'][:2], strict=True):
        auth = {'Authorization': f"Bearer {user['token']}"}
        url = BACKEND+'/auth/page-context'
        reference = (await client.get(url, headers=auth)).raise_for_status().json()
        full = (await client.get(url, params={'reuse_viewer': 'true'}, headers=auth)).raise_for_status().json()
        revision = full.get('viewer_revision')
        hit = (await client.get(url, params={'reuse_viewer': 'true', 'viewer_revision': revision or ''},
                                headers=auth)).raise_for_status().json()
        assert full['profile'] == reference['profile'] and full['preferences'] == reference['preferences']
        assert full['user'] == reference['user'] == hit['user']
        assert full['notifications'] == reference['notifications'] == hit['notifications']
        assert all(value == reference['settings'][key] for key, value in full['settings'].items())
        if revision is not None:
            assert hit['profile'] is None and hit['preferences'] is None and hit['settings'] is None
        results[label] = {'reuse_supported': revision is not None}
        for variant, value in [('legacy', reference), ('initial', full), ('repeat', hit)]:
            body = json.dumps(value, separators=(',', ':')).encode()
            results[label][variant] = {'bytes': len(body), 'gzip_bytes': len(gzip.compress(body, mtime=0))}
    (state/'viewer-state-context-delivery.json').write_text(json.dumps(results, indent=2))


async def main(state):
    check_environment()
    fixture = json.loads((state/'fixture.json').read_text())
    db = await asyncpg.connect(host='127.0.0.1', port=57639, user='anylist_stress', database='anylist_test_stress')
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=12) as client:
            if '--warm-recheck' in sys.argv[2:]:
                from viewer_state_warm import run
                await run(client, db, fixture, state, Replay, counters)
                return
            notification_journey = '--notification-journey' in sys.argv[2:]
            if notification_journey:
                await seed_notification_cases(db, fixture)
                await verify_notification_cases(client, fixture)
                await compare_context_delivery(client, fixture, state)
            if '--profile-reuse' in sys.argv[2:]:
                shapes = {}
                for user in fixture['users'][:2]:
                    url = f"{BACKEND}/tracking/profile/{user['username']}/movie/index"
                    response = (await client.get(url, headers={'Authorization': f"Bearer {user['token']}"})).raise_for_status()
                    data = response.json()
                    shapes[user['username']] = {'complete': data['complete'], 'entries': len(data['results']),
                        'raw': len(response.content), 'gzip': len(gzip.compress(response.content, compresslevel=6))}
                (state/'viewer-state-profile-index.json').write_text(json.dumps(shapes, indent=2))
                browser = await asyncio.create_subprocess_exec(
                    os.environ['STRESS_K6'], 'run', '--quiet', '--no-usage-report',
                    str(Path(__file__).with_name('viewer-profile-reuse.js')), env={**os.environ,
                        'STRESS_FIXTURE': str(state/'fixture.json'),
                        'STRESS_K6_SUMMARY': str(state/'viewer-profile-reuse.json'),
                    })
                if await browser.wait():
                    raise RuntimeError('Profile reuse browser probe failed')
                return
            primer = Replay(client, fixture)
            for turn in range(4):
                await primer.journey(fixture['users'][turn % 2], turn)
            if primer.failures:
                raise RuntimeError(json.dumps(primer.failures))
            if '--attribution-only' in sys.argv[2:]:
                await sample(client, db, fixture, 1, 8, state)
                await sample(client, db, fixture, 12, 8, state)
                await notification_navigation(client, fixture, state)
                return
            if notification_journey:
                await notification_navigation(client, fixture, state)
            else:
                await inspect_selective(client, db, fixture, state)
                save(state, await compare(db, fixture))
            await sample(client, db, fixture, 1, 8, state)
            await sample(client, db, fixture, 12, 8, state)
            if os.environ.get('STRESS_K6'):
                browser = await asyncio.create_subprocess_exec(
                    os.environ['STRESS_K6'], 'run', '--quiet', '--no-usage-report',
                    str(Path(__file__).with_suffix('.js')), env={**os.environ,
                        'STRESS_FIXTURE': str(state/'fixture.json'),
                        'STRESS_K6_SUMMARY': str(state/'viewer-state-browser.json'),
                        'STRESS_VIEWER_NOTIFY': str(int(notification_journey)),
                    })
                if await browser.wait():
                    raise RuntimeError('Viewer-state browser probe failed')
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1])))
