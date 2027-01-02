"""Prepare the local movie first screen independently of viewer state."""

import asyncio
from datetime import datetime
import logging

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.game_source_cache import session_factory
from core.media_credits import credit_delivery
from core.media_details import screen_work, work_details
from core.media_images import screen_images
from core.read_models import DocumentKey, Source, available_document, is_current, observe_sources, publish
from core.screen_primary import screen_primary, snapshot_status
from models import Media, MediaType

logger = logging.getLogger(__name__)
_scheduled = set()
_LIMIT = 2
_ARTWORK_FIELDS = ('poster', 'backdrop', 'backdrop_fallback', 'backdrop_fallbacks', 'artwork_preview')
_TRY_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')


def enabled():
    return True


def movie_key(media_id):
    return screen_key(media_id, MediaType.movie)


def screen_key(media_id, kind):
    return DocumentKey(f'{kind.value}_detail', str(media_id), 'original', 3)


def screen_sources(media, work):
    prefix = media.media_type.value
    scope = 'media' if media.media_type == MediaType.movie else 'series_media'
    sources = {Source(scope, media.id), Source('media_link', media.id)}
    for provider in ('tmdb', 'tvdb'):
        if native := getattr(media, provider + '_id'):
            sources.add(Source(f'{provider}.{prefix}', native))
    if work:
        sources.update({Source('title_display', work.id), Source(f'{prefix}_credits', work.id),
                        Source(f'{prefix}_snapshots', work.id)})
    return sources


async def read(db, media_id, authorize):
    return await available_document(db, movie_key(media_id), authorize=authorize, enabled=True, allow_stale=False)


_DEFAULT_READ = read


def schedule(background_tasks, engine, media_id, kind=MediaType.movie):
    from core.rebuild_coalescer import coalescer, debounce_seconds

    if debounce_seconds() > 0:
        coalescer.schedule('screen_detail', (id(engine), media_id, kind.value), lambda: _run_build(engine, media_id, kind))
        return
    task = (engine, media_id)
    if task in _scheduled or len(_scheduled) >= _LIMIT:
        return
    _scheduled.add(task)
    background_tasks.add_task(_run_build, engine, media_id, kind)


async def _run_build(engine, media_id, kind=MediaType.movie):
    try:
        for attempt in range(3):
            try:
                await asyncio.wait_for(build(engine, media_id, kind), timeout=5)
                return
            except SQLAlchemyError as error:
                sqlstate = getattr(getattr(error, 'orig', None), 'sqlstate', None) or getattr(
                    getattr(error, 'orig', None), 'pgcode', None
                )
                if sqlstate == '40001' and attempt < 2:
                    await asyncio.sleep(0.025 * (attempt + 1))
                    continue
                raise
    except (asyncio.TimeoutError, SQLAlchemyError) as error:
        logger.warning('%s detail projection deferred for %s (%s)', kind.value, media_id, type(error).__name__)
    finally:
        _scheduled.discard((engine, media_id))


async def build(engine, media_id, kind=MediaType.movie):
    sessions = session_factory(engine)
    async with sessions.begin() as db:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        # A separate namespace keeps title locks disjoint from the global slots.
        if not await db.scalar(_TRY_LOCK, {'namespace': 724160, 'id': media_id}):
            return False
        for slot in range(_LIMIT):
            if await db.scalar(_TRY_LOCK, {'namespace': 724161, 'id': slot}):
                break
        else:
            return False
        key = screen_key(media_id, kind)
        if await is_current(db, key):
            return True
        media = await db.get(Media, media_id)
        if not media or media.media_type != kind:
            return False
        work = await screen_work(db, media)
        sources = screen_sources(media, work)
        details = await work_details(db, work, include_related=False, projection_sources=sources)
        if kind == MediaType.series:
            schedule_fields = {}
            primary, ready_until = await screen_primary(db, media, work, include_cutoff=True,
                                                        deferred_schedule=schedule_fields)
        else:
            primary, ready_until = await screen_primary(db, media, work, include_cutoff=True)
        images = screen_images(media, details)
        payload = {
            'details': {field: value for field, value in details.items()
                        if field not in ('posters', 'artwork', 'relations', 'similar')},
            'primary': primary,
            'artwork': {field: images.get(field) for field in _ARTWORK_FIELDS},
            'ready_until': ready_until.isoformat() if ready_until else None,
            'credit_readiness': await credit_delivery(db, media, work),
        }
        if kind == MediaType.series:
            payload['airing_fallback'] = schedule_fields
        revisions = await observe_sources(db, sources)
        # FOR SHARE on a revision changed since this repeatable-read snapshot
        # raises a serialization error. A later request can rebuild from it.
        await db.execute(text("SET LOCAL lock_timeout = '100ms'"))
        return await publish(db, key, revisions, payload)


def unpack(document):
    payload = document.payload
    cutoff = payload['ready_until']
    return (payload['details'], payload['primary'],
            snapshot_status(datetime.fromisoformat(cutoff) if cutoff else None), payload['artwork'])
