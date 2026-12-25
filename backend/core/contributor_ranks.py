"""Maintain default-policy ranks off the request path, in bounded transactions."""
import asyncio
import logging
from datetime import date

from sqlalchemy import text

from core.discovery_policy import DEFAULT_MIN_POPULARITY
from core.result_categories import default_excluded_categories
from db import AsyncSessionLocal

log = logging.getLogger(__name__)

# A dirty marker is removed before reading facts, in the same transaction.
# A concurrent change either precedes that read or leaves a new marker.
_REFRESH = text("""
WITH roots AS (
    SELECT unnest(CAST(:ids AS integer[])) AS id
), facts AS MATERIALIZED (
    SELECT r.id, CASE WHEN p.kind='organization' THEN 'studio'
        WHEN c.section='actor' THEN 'actor' ELSE 'staff' END AS section,
        w.work_id, w.popularity, w.votes, w.released, w.anime, c.person_popularity, c.credit_id
    FROM roots r
    JOIN catalogue_entities p ON coalesce(p.canonical_person_id,p.canonical_company_id,p.id)=r.id
    JOIN contributor_search_credit c ON c.contributor_id=p.id
    JOIN contributor_search_work w ON w.work_id=c.work_id
    WHERE ((p.kind='organization' AND c.section='producer'
                AND w.popularity >= :minimum AND w.released > '0000')
        OR (p.kind='person' AND NOT c.studio_only AND NOT (w.movie AND c.series_only)))
      AND NOT (w.categories && CAST(:excluded AS integer[]))
      AND (NOT w.movie OR w.runtime IS NULL OR w.runtime >= 30)
      AND NOT EXISTS (SELECT 1 FROM catalogue_legacy_links l JOIN media m ON m.id=l.media_id
                      WHERE l.entity_id=w.work_id AND m.adult)
), stats AS (
    SELECT id, section || mode.suffix AS field,
           jsonb_build_array(count(DISTINCT work_id), max(released), max(popularity), max(votes),
              (array_agg(person_popularity ORDER BY credit_id DESC)
                  FILTER (WHERE person_popularity IS NOT NULL))[1]) AS value
    FROM facts CROSS JOIN (VALUES (''), ('+anime')) mode(suffix)
    WHERE (NOT anime OR suffix<>'') AND (section<>'studio' OR released<=:today)
    GROUP BY id,section,suffix
), ranks AS (
    SELECT id,jsonb_object_agg(field,value) AS data FROM stats GROUP BY id
), expiry AS (
    SELECT id,min(released) AS until FROM facts WHERE section='studio' AND released>:today GROUP BY id
)
INSERT INTO contributor_rank(entity_id,facts,valid_until)
SELECT r.id,coalesce(s.data,'{}'::jsonb),e.until
FROM roots r JOIN catalogue_contributor_search cs ON cs.entity_id=r.id AND cs.work_count>0
LEFT JOIN ranks s USING(id) LEFT JOIN expiry e USING(id)
ON CONFLICT(entity_id) DO UPDATE SET facts=excluded.facts, valid_until=excluded.valid_until
""")


async def refresh(db, ids):
    if not ids:
        return
    await db.execute(text('DELETE FROM contributor_rank_dirty WHERE entity_id=ANY(CAST(:ids AS integer[]))'),
                     {'ids': ids})
    # A studio can lose its final credit while waiting for a future release.
    # Retire its old expiry so it cannot be selected forever by the worker.
    await db.execute(text("""DELETE FROM contributor_rank r USING catalogue_contributor_search s
        WHERE r.entity_id=s.entity_id AND s.work_count=0 AND r.entity_id=ANY(CAST(:ids AS integer[]))"""),
        {'ids':ids})
    await db.execute(_REFRESH, {'ids':ids, 'today':date.today().isoformat(),
                                'minimum':DEFAULT_MIN_POPULARITY, 'excluded':default_excluded_categories()})


async def drain(factory=AsyncSessionLocal, *, check_expiry=True):
    async with factory.begin() as db:
        ids = list(await db.scalars(text("""SELECT entity_id FROM contributor_rank_dirty
            ORDER BY changed_at,entity_id LIMIT 250 FOR UPDATE SKIP LOCKED""")))
        if not ids and check_expiry:
            ids = list(await db.scalars(text("""SELECT entity_id FROM contributor_rank
                WHERE valid_until<=:today ORDER BY valid_until,entity_id LIMIT 250"""),
                {'today':date.today().isoformat()}))
        await refresh(db, ids)
        return len(ids)


async def scheduler():
    from core.config import settings
    from core.worker_signals import TopicWaiter
    if not settings.local_contributor_search_enabled:
        return
    waiter = TopicWaiter('contributor_ranks')
    last_expiry_day = None
    while True:
        waiter.clear()
        today = date.today()
        check_expiry = today != last_expiry_day
        try:
            count = await drain(check_expiry=check_expiry)
            if count == 0 and check_expiry:
                last_expiry_day = today
        except Exception:
            log.exception('Could not refresh contributor search ranks')
            count = 0
        if count:
            await asyncio.sleep(.2)
        else:
            await waiter.wait(300)


async def backfill():
    after = total = 0
    while True:
        async with AsyncSessionLocal.begin() as db:
            ids = list(await db.scalars(text("""SELECT s.entity_id FROM catalogue_contributor_search s
                WHERE s.entity_id>:after AND s.work_count>0 AND NOT EXISTS (
                    SELECT FROM contributor_rank r WHERE r.entity_id=s.entity_id)
                ORDER BY s.entity_id LIMIT 3000"""), {'after':after}))
            if not ids:
                break
            await refresh(db, ids)
            total += len(ids)
            after = ids[-1]
        if total % 30000 == 0:
            print('ranks',total,'after',after,flush=True)
        await asyncio.sleep(.02)
    print('ranks complete',total,flush=True)


if __name__ == '__main__':
    asyncio.run(backfill())
