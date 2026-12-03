"""Bound and fence background publication for profile sections."""

import logging

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from core import read_models
from core.game_source_cache import session_factory
from models import User


_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_pending = set()
logger = logging.getLogger(__name__)


async def build(engine, user_id, key, load, *, usable=None):
    flight = (engine, key)
    if flight in _pending or len(_pending) >= 2:
        return
    _pending.add(flight)
    try:
        async with session_factory(engine).begin() as db:
            await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
            if not await db.scalar(_LOCK, {'namespace': 724172, 'id': user_id}):
                return
            for slot in range(2):
                if await db.scalar(_LOCK, {'namespace': 724173, 'id': slot}):
                    break
            else:
                return
            if not await db.scalar(select(User.id).where(User.id == user_id)):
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
    finally:
        _pending.discard(flight)
