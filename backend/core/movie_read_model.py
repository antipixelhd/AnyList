"""Prepare the local movie first screen independently of viewer state."""

import asyncio
from datetime import datetime
import logging
import os

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.config import settings
from core.game_source_cache import session_factory
from core.media_details import screen_work, work_details
from core.media_images import screen_images
from core.read_models import DocumentKey, Source, available_document, observe_sources, publish, read_document
from core.screen_primary import screen_primary, snapshot_status
from models import Media, MediaType

logger = logging.getLogger(__name__)
_scheduled = set()
_LIMIT = 2
_ARTWORK_FIELDS = ('poster', 'backdrop', 'backdrop_fallback', 'backdrop_fallbacks', 'artwork_preview')
_TRY_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')


def enabled():
    override = settings.movie_detail_read_model
    return override if override is not None else os.getenv('PREVIEW_SLOT') == 'beta'


def movie_key(media_id):
    return DocumentKey('movie_detail', str(media_id), 'original', 1)


async def read(db, media_id, authorize):
    return await available_document(db, movie_key(media_id), authorize=authorize, enabled=True, allow_stale=False)


def schedule(background_tasks, engine, media_id):
    task = (engine, media_id)
    if task in _scheduled or len(_scheduled) >= _LIMIT:
        return
    _scheduled.add(task)
    background_tasks.add_task(_run_build, engine, media_id)


async def _run_build(engine, media_id):
    try:
        await asyncio.wait_for(build(engine, media_id), timeout=5)
    except (asyncio.TimeoutError, SQLAlchemyError) as error:
        logger.warning('Movie detail projection deferred for %s (%s)', media_id, type(error).__name__)
    finally:
        _scheduled.discard((engine, media_id))


async def build(engine, media_id):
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
        key = movie_key(media_id)
        if await read_document(db, key, allow_stale=False):
            return True
        media = await db.get(Media, media_id)
        if not media or media.media_type != MediaType.movie:
            return False
        sources = {Source('media', media.id), Source('media_link', media.id)}
        for provider in ('tmdb', 'tvdb'):
            if native := getattr(media, provider + '_id'):
                sources.add(Source(provider + '.movie', native))
        work = await screen_work(db, media)
        if work:
            sources.update({Source('entity', work.id), Source('movie_credits', work.id),
                            Source('movie_snapshots', work.id)})
        details = await work_details(db, work, include_related=False, projection_sources=sources)
        primary, ready_until = await screen_primary(db, media, work, include_cutoff=True)
        images = screen_images(media, details)
        payload = {
            'details': {field: value for field, value in details.items()
                        if field not in ('posters', 'artwork', 'relations', 'similar')},
            'primary': primary,
            'artwork': {field: images.get(field) for field in _ARTWORK_FIELDS},
            'ready_until': ready_until.isoformat() if ready_until else None,
        }
        revisions = await observe_sources(db, sources)
        # FOR SHARE on a revision changed since this repeatable-read snapshot
        # raises a serialization error. A later request can rebuild from it.
        return await publish(db, key, revisions, payload)


def unpack(document):
    payload = document.payload
    cutoff = payload['ready_until']
    return (payload['details'], payload['primary'],
            snapshot_status(datetime.fromisoformat(cutoff) if cutoff else None), payload['artwork'])
