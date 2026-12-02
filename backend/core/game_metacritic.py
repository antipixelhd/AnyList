"""Refresh referenced Metacritic results for recently released, active games."""
import asyncio
import json
import logging
import re
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import aliased

from core import catalogue
from core.catalogue_providers import ProviderError
from core.game_source_cache import SCHEMA_VERSION, utcnow
from core.game_types import INDEPENDENT
from core.game_work import Priority, PriorityYield, work_context
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_runner import GameMapperInterest

KIND = 'game_metacritic'
SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,180}')
logger = logging.getLogger(__name__)


def observation(rows):
    if not isinstance(rows, list) or len(rows) >= 50:
        raise ProviderError('bad_response')
    candidates = defaultdict(list)
    for row in rows:
        fields = {key: value['value'] for key, value in row.items()}
        slug = fields.get('slug', '')
        if not SLUG.fullmatch(slug):
            continue
        candidates[(fields['item'], slug)].append(fields)
    if len(candidates) != 1:
        return {}
    (_, slug), records = next(iter(candidates.items()))
    url = f'https://www.metacritic.com/game/{slug}/'
    scores = defaultdict(set)
    for fields in records:
        score = re.fullmatch(r'(100|[0-9]{1,2})/100', fields.get('score', '').strip())
        reference = fields.get('reference', '')
        if not score or not reference.startswith('https://'):
            continue
        try:
            parsed = urlsplit(reference)
        except ValueError:
            continue
        path = f'/game/{slug}'
        if (parsed.netloc in ('www.metacritic.com', 'metacritic.com')
                and parsed.path.rstrip('/') in (path, f'{path}/critic-reviews')):
            scores[fields.get('at', '')].add((int(score[1]), reference))
    latest = scores[max(scores)] if scores else set()
    values = {score for score, _ in latest}
    value = next(iter(values)) if len(values) == 1 else None
    score_url = min(reference for _, reference in latest) if value is not None else url
    return {'url': url, 'score': value, 'score_url': score_url}


def freshness(value):
    return timedelta(days=30 if value.get('score') is not None else 1)


def published_review(work):
    attrs = work.attributes or {}
    review = attrs.get('metacritic_review') or {}
    if (review.get('igdb_id') == str(attrs.get('igdb_id')) and
            review.get('igdb_slug') == attrs.get('igdb_slug') and review.get('url')):
        return review
    return {}


async def lookup(sources, native, slug):
    if not re.fullmatch(r'[1-9][0-9]{0,10}', native) or not SLUG.fullmatch(slug):
        raise ProviderError('invalid_request')
    query = f'''
        SELECT DISTINCT ?item ?slug ?score ?at ?reference WHERE {{
          ?item p:P5794 ?binding; wdt:P12054 ?slug.
          ?binding ps:P5794 {json.dumps(slug)}; pq:P9043 ?id; wikibase:rank ?rank.
          FILTER(STR(?id) = {json.dumps(native)} && ?rank != wikibase:DeprecatedRank)
          OPTIONAL {{
            ?item p:P444 ?review.
            ?review ps:P444 ?score; pq:P447 wd:Q150248; wikibase:rank ?reviewRank.
            FILTER(?reviewRank != wikibase:DeprecatedRank)
            OPTIONAL {{ ?review pq:P585 ?at }}
            ?review (pq:P2699|pq:P854|prov:wasDerivedFrom/pr:P854) ?reference.
          }}
        }} LIMIT 50
    '''
    response = await sources.request('wikidata', 'https://query.wikidata.org/sparql',
                                     params={'query': query, 'format': 'json'})
    return observation((response.get('results') or {}).get('bindings'))


class GameMetacritic:
    def __init__(self, sessions, sources=None):
        from core.game_browse_sources import GameBrowseSources
        self.sessions = sessions
        self.sources = sources or GameBrowseSources(sessions)

    async def refresh(self, work_id, native, slug):
        async def load():
            result = await lookup(self.sources, native, slug)
            async with self.sessions() as db:
                work = await db.get(CatalogueEntity, work_id, with_for_update=True)
                if work and (work.attributes or {}).get('igdb_slug') == slug and await db.scalar(
                    select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id == work_id,
                        CatalogueIdentity.namespace == 'igdb.game', CatalogueIdentity.external_id == native)
                ):
                    previous = (work.attributes or {}).get('metacritic_review')
                    if not result and not previous:
                        return result
                    publication = {**result, 'igdb_id': native, 'igdb_slug': slug}
                    if publication != previous:
                        catalogue.merge_fields(work, {'attributes': {'metacritic_review': publication}}, 'wikidata')
                        await db.commit()
            return result

        with work_context(Priority.AUTOMATIC, 'automatic', replace=True):
            await self.sources.cache.refresh('wikidata', KIND, f'{native}:{slug}', load, freshness, timedelta(days=30))

    async def tick(self):
        stamp = utcnow()
        identity = aliased(CatalogueIdentity)
        cached = aliased(MetadataSnapshot)
        attributes = CatalogueEntity.attributes
        published = attributes['release_date'].astext
        slug = attributes['igdb_slug'].astext
        async with self.sessions() as db:
            recent = await db.execute(
                select(CatalogueEntity.id, identity.external_id, slug)
                .join(identity, and_(identity.entity_id == CatalogueEntity.id, identity.namespace == 'igdb.game',
                                     identity.external_id == attributes['igdb_id'].astext))
                .outerjoin(cached, and_(cached.provider == 'wikidata', cached.kind == KIND,
                                       cached.external_id == f'{SCHEMA_VERSION}:' + identity.external_id + ':' + slug))
                .where(CatalogueEntity.kind == 'game', attributes['release_date_precision'].astext == 'day',
                       attributes['game_class'].astext.in_(INDEPENDENT),
                       attributes['mobile_only'].astext.is_distinct_from('true'),
                       slug.op('~')('^[a-z0-9][a-z0-9_-]{0,180}$'),
                       published.between((stamp.date() - timedelta(days=30)).isoformat(),
                                         (stamp.date() + timedelta(days=3)).isoformat()),
                       or_(cached.expires_at.is_(None), cached.expires_at <= stamp),
                       or_(cached.next_attempt_at.is_(None), cached.next_attempt_at <= stamp),
                       or_(cached.lease_until.is_(None), cached.lease_until <= stamp),
                       select(GameMapperInterest.game).where(GameMapperInterest.game == identity.external_id,
                           GameMapperInterest.category <= 2, GameMapperInterest.expires_at > stamp).exists())
                .order_by(published.desc(), CatalogueEntity.id).limit(4)
            )
            games = recent.all()
        for work_id, native, slug in games:
            try:
                await self.refresh(work_id, native, slug)
            except ProviderError as error:
                logger.debug('Metacritic refresh deferred for %s (%s)', native, error.code)


async def scheduler():
    from db import AsyncSessionLocal
    service = GameMetacritic(AsyncSessionLocal)
    while True:
        try:
            await service.tick()
        except PriorityYield:
            if asyncio.current_task().cancelling():
                raise
        except Exception:
            logger.exception('Metacritic refresh scan deferred')
        await asyncio.sleep(300)
