"""Bound and fence background publication for profile sections."""

import logging
from contextlib import asynccontextmanager

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from core import read_models
from core.game_source_cache import session_factory
from models import User


_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_pending = set()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def publication(engine, user_ids, key):
    """Share the profile builder's per-account and global admission limits."""
    flight = (engine, key)
    if flight in _pending or len(_pending) >= 2:
        yield None
        return
    _pending.add(flight)
    try:
        async with session_factory(engine).begin() as db:
            await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
            for user_id in user_ids:
                if not await db.scalar(_LOCK, {'namespace': 724172, 'id': user_id}):
                    yield None
                    return
            for slot in range(2):
                if await db.scalar(_LOCK, {'namespace': 724173, 'id': slot}):
                    break
            else:
                yield None
                return
            yield db
    finally:
        _pending.discard(flight)


async def build(engine, user_id, key, load, *, usable=None):
    try:
        async with publication(engine, [user_id], key) as db:
            if db is None or not await db.scalar(select(User.id).where(User.id == user_id)):
                return
            current = await read_models.read_document(db, key, allow_stale=False)
            if current is not None and (usable is None or usable(current.payload)):
                return
            payload, sources = await load(db)
            revisions = await read_models.observe_sources(db, sources)
            await db.execute(text("SET LOCAL lock_timeout = '50ms'"))
            await read_models.publish(db, key, revisions, payload)
    except SQLAlchemyError as error:
        logger.warning('Prepared profile section %s deferred (%s)', key.variant, type(error).__name__)
