"""Separate current document reads from idle workers on the disposable viewer stack."""

import asyncio
import json
import time
from collections import Counter

from fixture import TITLE_BASE
from load import BACKEND


async def document_state(db, media_id):
    rows = await db.fetch("""
        SELECT doc.namespace, doc.revision, ARRAY(
            SELECT DISTINCT dep.scope
            FROM jsonb_to_recordset(doc.dependencies) dep(scope text, source_id bigint, revision bigint)
            LEFT JOIN read_model_source_revisions source USING (scope, source_id)
            WHERE coalesce(source.deleted, false) OR coalesce(source.revision, 0) <> dep.revision
            ORDER BY dep.scope
        ) AS changed_sources
        FROM read_model_documents doc
        WHERE doc.identity = $1 AND (doc.namespace, doc.variant, doc.schema_version)
            IN (('movie_detail', 'original', 3), ('screen_related', 'detail', 2))
        """, str(media_id))
    return {row['namespace']: {'revision': row['revision'], 'changed_sources': row['changed_sources']} for row in rows}


async def mapper_cursor(db):
    row = await db.fetchrow("""
        SELECT payload->'list_source' AS list_source, payload->'list_cursor' AS list_cursor,
            payload->>'lists_due' AS lists_due
        FROM game_mapper_state WHERE id = 1
        """)
    return dict(row) if row else {}


async def run(client, db, fixture, state, replay_type, counters):
    user, media_id = fixture['users'][0], fixture['media'][0]
    browse_ids = None

    def same_browse_results(response):
        nonlocal browse_ids
        current = [(row.get('id'), row.get('tmdb_id')) for row in response.json()['results']]
        if browse_ids is None:
            browse_ids = current
        return bool(current) and current == browse_ids

    pages = {
        'detail': (f'/title/{media_id}', lambda r: f'Stress Atlas {TITLE_BASE}'.encode() in r.content),
        'list': (f'/user/{user["username"]}/movies', lambda r: b'data-list-title-label>Stress Atlas ' in r.content),
        'browse_shell': ('/browse?type=movie&sort=popular', lambda r: b'data-browse-region' in r.content),
        'browse_data': ('/api/proxy/tracking/browse?media_type=movie&region=US&sort=popular',
                        same_browse_results),
    }

    async def metrics(origin):
        return (await client.get(origin+'/__stress/metrics')).raise_for_status().json()

    initial = await metrics(BACKEND)
    origins = [BACKEND, *(reader['origin'] for reader in initial['read_workers'])]

    async def take():
        return await asyncio.gather(*(metrics(origin) for origin in origins))

    async def sample(label, repeats=0):
        cursor_start = await mapper_cursor(db)
        await db.execute('SELECT stress_metrics.pg_stat_statements_reset()')
        before = await take()
        start = time.monotonic()
        replay = replay_type(client, fixture)
        if repeats:
            path, verify = pages[label]
            for _ in range(repeats):
                if not await replay.get(user, label, path, verify):
                    raise RuntimeError(json.dumps(replay.failures))
        else:
            await asyncio.sleep(20)
        elapsed = time.monotonic()-start
        after = await take()
        sql = await counters(db)
        tagged = Counter()
        providers = Counter()
        for a, b in zip(before, after, strict=True):
            for key, n in b['sql'].items():
                if key.startswith(('origin:', 'write_origin:', 'provider_origin:')):
                    tagged[key] += n-a['sql'].get(key, 0)
            for key, n in b['providers'].items():
                providers[key] += n-a['providers'].get(key, 0)
        # Reader dispatch counts the same request at ingress and on the
        # worker. Use ingress for requests and all processes for SQL.
        routes = {route: count-before[0]['routes'].get(route, 0) for route, count in after[0]['routes'].items()
                  if count != before[0]['routes'].get(route, 0)}
        return {
            **replay.summary(), 'elapsed_seconds': round(elapsed, 3), 'sql': sql,
            'attribution': dict(+tagged), 'upstream_routes': routes, 'provider_requests': dict(+providers),
            'mapper_cursor': [cursor_start, await mapper_cursor(db)],
        }

    observations = {'startup_idle': await sample('startup_idle')}
    primer = replay_type(client, fixture)
    for path, verify in pages.values():
        if not await primer.get(user, 'prime', path, verify):
            raise RuntimeError(json.dumps(primer.failures))
    async def prime_title():
        # A previous visit alone does not establish a warm hit.
        for _ in range(20):
            current = await document_state(db, media_id)
            if current.keys() == {'movie_detail', 'screen_related'} and not any(
                row['changed_sources'] for row in current.values()
            ):
                return current
            path, verify = pages['detail']
            if not await primer.get(user, 'prime_title', path, verify):
                raise RuntimeError(json.dumps(primer.failures))
            await asyncio.sleep(.5)
        raise RuntimeError('Movie and related documents did not become current')

    before_idle = await prime_title()
    observations['settled_idle'] = await sample('settled_idle')
    observations['settled_idle']['documents'] = [before_idle, await document_state(db, media_id)]
    for attempt in range(3):
        expected = await prime_title()
        detail = await sample('detail', repeats=12)
        actual = await document_state(db, media_id)
        detail['documents'] = [expected, actual]
        if actual == expected:
            observations['detail'] = detail
            break
        observations[f'detail_invalidated_{attempt + 1}'] = detail
    for label in ('list', 'browse_shell', 'browse_data'):
        observations[label] = await sample(label, repeats=12)
    observations['after_idle'] = await sample('after_idle')
    (state/'viewer-state-warm-recheck.json').write_text(json.dumps(observations, indent=2))
    if 'detail' not in observations:
        raise RuntimeError('Title sources changed during every sampled repeat interval')
