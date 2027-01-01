"""Rebuildable detail cards with direct graph and target dependencies."""

import asyncio
import logging

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from core.game_source_cache import session_factory
from core.media_details import screen_work
from core.media_related import catalogue_related, screen_related_candidates
from core.read_models import DocumentKey, Source, current_document, is_current, observe_sources, publish
from models import Media, MediaType
from models.catalogue import CatalogueEntity


_LIMIT = 2
_pending = set()
_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
logger = logging.getLogger(__name__)


def enabled():
    return True


def document_key(game, identity):
    kind = 'game' if game else 'screen'
    return DocumentKey(f'{kind}_related', str(identity), 'detail', 2)


def current(game, identity):
    document = current_document(document_key(game, identity)).subquery()
    return select(document.c.payload)


def schedule(background, engine, identity, *, game=False):
    from core.rebuild_coalescer import coalescer, debounce_seconds

    if debounce_seconds() > 0:
        coalescer.schedule('related_detail', (id(engine), identity, bool(game)), lambda: _run_build(engine, identity, game))
        return
    background.add_task(_run_build, engine, identity, game)


async def _run_build(engine, identity, game):
    slot = (engine, identity, game)
    if slot in _pending or len(_pending) >= _LIMIT:
        return
    _pending.add(slot)
    try:
        for attempt in range(3):
            try:
                async with asyncio.timeout(5):
                    await build(engine, identity, game=game)
                return
            except SQLAlchemyError as error:
                sqlstate = getattr(getattr(error, 'orig', None), 'sqlstate', None) or getattr(
                    getattr(error, 'orig', None), 'pgcode', None
                )
                if sqlstate == '40001' and attempt < 2:
                    await asyncio.sleep(0.025 * (attempt + 1))
                    continue
                raise
    except (TimeoutError, SQLAlchemyError) as error:
        logger.warning('Related detail projection deferred for %s (%s)', identity, type(error).__name__)
    finally:
        _pending.discard(slot)


async def build(engine, identity, *, game=False):
    async with session_factory(engine).begin() as db:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        if not await db.scalar(_LOCK, {'namespace': 724167 if game else 724166, 'id': identity}):
            return False
        for slot in range(_LIMIT):
            if await db.scalar(_LOCK, {'namespace': 724168, 'id': slot}):
                break
        else:
            return False
        if await is_current(db, document_key(game, identity)):
            return True

        if game:
            work = await db.get(CatalogueEntity, identity)
            if work is None or work.kind != 'game':
                return False
            sources = {Source('related_card', identity)}
            cards = await catalogue_related(db, identity, 'game', projection_sources=sources, all_candidates=True)
        else:
            media = await db.get(Media, identity)
            if media is None or media.media_type not in (MediaType.movie, MediaType.series):
                return False
            kind = media.media_type.value
            sources = {Source('media', identity), Source('media_link', identity)}
            for provider in ('tmdb', 'tvdb'):
                if native := getattr(media, provider + '_id', None):
                    sources.add(Source(f'related_native_{provider}.{kind}', native))
            work = await screen_work(db, media)
            if work:
                sources.add(Source('related_card', work.id))
            graph = await catalogue_related(db, work.id if work else None, kind,
                projection_sources=sources, all_candidates=True)
            cards = await screen_related_candidates(db, media, graph, projection_sources=sources)

        revisions = await observe_sources(db, sources)
        await db.execute(text("SET LOCAL lock_timeout = '100ms'"))
        return await publish(db, document_key(game, identity), revisions, cards)
