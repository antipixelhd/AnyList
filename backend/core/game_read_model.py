"""Prepare viewer-neutral game presentation from the local catalogue."""

import asyncio
import logging
import os

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.config import settings
from core.game_source_cache import session_factory
from core.media_details import game_releases, primary_details, work_details
from core.read_models import DocumentKey, Source, observe_sources, publish, read_document
from models.catalogue import CatalogueEntity

logger = logging.getLogger(__name__)
_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_LIMIT = 2
_pending = set()


def enabled():
    override = settings.game_detail_read_model
    return override if override is not None else os.getenv('PREVIEW_SLOT') == 'beta'


def key(work_id):
    return DocumentKey('game_detail', str(work_id), 'original', 1)


def schedule(background, engine, work_id):
    background.add_task(_run_build, engine, work_id)


async def _run_build(engine, work_id):
    pending = (engine, work_id)
    if pending in _pending or len(_pending) >= _LIMIT:
        return
    _pending.add(pending)
    try:
        async with asyncio.timeout(5):
            await build(engine, work_id)
    except (TimeoutError, SQLAlchemyError) as error:
        logger.warning('Game projection deferred for %s (%s)', work_id, type(error).__name__)
    finally:
        _pending.discard(pending)


async def build(engine, work_id):
    async with session_factory(engine).begin() as db:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        if not await db.scalar(_LOCK, {'namespace': 724164, 'id': work_id}):
            return False
        for slot in range(_LIMIT):
            if await db.scalar(_LOCK, {'namespace': 724165, 'id': slot}):
                break
        else:
            return False
        document_key = key(work_id)
        if await read_document(db, document_key, allow_stale=False):
            return True
        work = await db.get(CatalogueEntity, work_id)
        if not work or work.kind != 'game':
            return False
        sources = {Source('entity', work_id), Source('game_detail_display', work_id)}
        details = await work_details(db, work, include_related=False, projection_sources=sources)
        details.pop('game_character_status', None)
        primary = primary_details(work, details['artwork'])
        primary.pop('background_status', None)
        payload = {'details': details, 'primary': primary,
                   'releases': await game_releases(db, work, projection_sources=sources)}
        revisions = await observe_sources(db, sources)
        return await publish(db, document_key, revisions, payload)
