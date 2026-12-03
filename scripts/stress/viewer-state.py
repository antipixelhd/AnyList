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
    start = time.monotonic()
    successes = 0
    for batch in range(count):
        users = [low if batch % 2 == 0 else large, *fixture['users'][2:width+1]]
        successes += sum(await asyncio.gather(*(replay.journey(user, batch) for user in users)))
        if batch + 1 < count:
            await asyncio.sleep(.8)
    elapsed = time.monotonic()-start
    after = (await client.get(BACKEND+'/__stress/metrics')).raise_for_status().json()
    routes = {route: count-before['routes'].get(route, 0) for route, count in after['routes'].items()
              if count != before['routes'].get(route, 0)}
    providers = {name: count-before['providers'].get(name, 0) for name, count in after['providers'].items()
                 if count != before['providers'].get(name, 0)}
    result = {**replay.summary(), 'users': width, 'rounds': count, 'elapsed_seconds': round(elapsed, 3),
              'successes': successes, 'successful_journeys_per_second': round(successes/elapsed, 3),
              'upstream_routes': routes, 'provider_requests': providers, 'sql': await counters(db)}
    (state / f'viewer-state-http-{width}.json').write_text(json.dumps(result, indent=2))
    print(json.dumps({key: value for key, value in result.items() if key != 'sql'}), flush=True)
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


async def main(state):
    check_environment()
    fixture = json.loads((state/'fixture.json').read_text())
    db = await asyncpg.connect(host='127.0.0.1', port=57639, user='anylist_stress', database='anylist_test_stress')
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=12) as client:
            primer = Replay(client, fixture)
            for turn in range(4):
                await primer.journey(fixture['users'][turn % 2], turn)
            if primer.failures:
                raise RuntimeError(json.dumps(primer.failures))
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
                    })
                if await browser.wait():
                    raise RuntimeError('Viewer-state browser probe failed')
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1])))
