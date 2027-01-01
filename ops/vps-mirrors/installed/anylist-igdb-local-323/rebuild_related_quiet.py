"""Bounded 24h quiet-period rebuild of stale already-materialized game_related documents.

Never materializes unvisited games, never makes provider HTTP calls, and yields between builds.
"""
import asyncio,fcntl,json,os,sys,time
from collections import Counter
from sqlalchemy import text
from core import related_read_model
from db import AsyncSessionLocal,engine
from edges import HOME

_STALE_RELATED = text("""
    SELECT document.identity
    FROM read_model_documents AS document
    CROSS JOIN LATERAL (
        SELECT bool_or(coalesce(source.revision, 0) <> dep.revision) AS stale,
               bool_or(coalesce(source.deleted, false)) AS deleted
        FROM jsonb_to_recordset(document.dependencies) AS dep(scope text, source_id bigint, revision bigint)
        LEFT JOIN read_model_source_revisions AS source USING (scope, source_id)
    ) AS validity
    WHERE document.namespace = 'game_related'
      AND document.variant = 'detail'
      AND document.schema_version = 2
      AND validity.stale
      AND NOT validity.deleted
    ORDER BY document.identity
    LIMIT :limit
""")


async def rebuild_stale(factory, eng, *, limit=250, cpu_budget_s=15.0, yield_s=0.05):
    t0 = time.monotonic()
    cpu0 = time.process_time()
    stats = Counter()
    async with factory() as db:
        identities = list(await db.scalars(_STALE_RELATED, {'limit': limit + 1}))
    has_more = len(identities) > limit
    batch = identities[:limit]
    stats['stale_found'] = len(batch)
    for ident in batch:
        if (time.process_time() - cpu0) >= cpu_budget_s:
            stats['cpu_budget_deferred'] += 1
            continue
        if not ident.isdecimal():
            stats['skipped'] += 1
            continue
        ok = await related_read_model.build(eng, int(ident), game=True)
        stats['rebuilt' if ok else 'skipped'] += 1
        if yield_s > 0:
            await asyncio.sleep(yield_s)
    return {
        'stats': dict(stats),
        'has_more': has_more or stats['cpu_budget_deferred'] > 0,
        'cpu_ms': int(round((time.process_time() - cpu0) * 1000)),
        'seconds': round(time.monotonic() - t0, 3),
    }


async def main():
    limit = int(sys.argv[sys.argv.index('--limit') + 1]) if '--limit' in sys.argv else 250
    cpu_budget = float(sys.argv[sys.argv.index('--cpu-budget') + 1]) if '--cpu-budget' in sys.argv else 15.0
    if os.nice(0) < 19:
        os.nice(19 - os.nice(0))
    async with engine.connect() as conn:
        if await conn.scalar(text('select current_database()')) != 'anylist_preview_beta':
            raise ValueError('wrong database')
    with (HOME / 'related-quiet.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = await rebuild_stale(AsyncSessionLocal, engine, limit=limit, cpu_budget_s=cpu_budget)
    print(json.dumps(result, sort_keys=True))
    await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
