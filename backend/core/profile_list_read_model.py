"""Prepared movie membership shared by authorized windows and explicit index reads."""

import asyncio
import logging
import os
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from core import read_models, screen_list
from core.config import settings
from core.game_source_cache import session_factory
from models import GlobalSettings, User


MOVIE_MEMBERSHIP_SCOPE = 'profile_movie_membership'
MAX_PREPARED_MEMBERS = 1000
_BUILDERS = 2
_pending = set()
_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
logger = logging.getLogger(__name__)


def enabled():
    return settings.profile_list_read_model is True or (
        settings.profile_list_read_model is None and os.getenv('PREVIEW_SLOT') == 'beta')


def movie_key(owner_id):
    return read_models.DocumentKey(MOVIE_MEMBERSHIP_SCOPE, str(owner_id), 'index', 1)


async def movie_members(db, background, owner_id):
    current = read_models.current_document(movie_key(owner_id)).subquery()
    visible = select(GlobalSettings.id).where(GlobalSettings.id == 1, GlobalSettings.show_anime.is_(True)).exists()
    show_anime, payload = (await db.execute(select(visible, select(current.c.payload).scalar_subquery()))).one()
    if payload is None:
        background.add_task(_run_build, db.bind, owner_id)
        return show_anime, None
    if (rows := payload['members']) is None:
        return show_anime, None
    excluded = set() if show_anime else set(payload['anime_ids'])
    members = []
    for identifier, title, status, score, progress, updated, year, genres, favorite, _, _ in rows:
        if identifier in excluded:
            continue
        members.append(screen_list.Member(identifier, title, status, score, progress,
            datetime.fromisoformat(updated) if updated else None, year or '', genres, favorite, len(members)))
    return show_anime, members


async def _run_build(engine, owner_id):
    key = (engine, owner_id)
    if key in _pending or len(_pending) >= _BUILDERS:
        return
    _pending.add(key)
    try:
        async with asyncio.timeout(5):
            await build_movie_membership(engine, owner_id)
    except (TimeoutError, SQLAlchemyError) as error:
        logger.warning('Movie list projection deferred for owner %s (%s)', owner_id, type(error).__name__)
    finally:
        _pending.discard(key)


async def build_movie_membership(engine, owner_id):
    async with session_factory(engine).begin() as db:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        if not await db.scalar(_LOCK, {'namespace': 724169, 'id': owner_id}):
            return False
        for slot in range(_BUILDERS):
            if await db.scalar(_LOCK, {'namespace': 724170, 'id': slot}):
                break
        else:
            return False
        if not await db.scalar(select(User.id).where(User.id == owner_id)):
            return False
        key = movie_key(owner_id)
        if await read_models.read_document(db, key, allow_stale=False) is not None:
            return True
        anime_ids = set()
        members = await screen_list.members(db, owner_id, 'movie', progress=True,
            cap=MAX_PREPARED_MEMBERS, show_anime=True, anime_ids=anime_ids)
        sources = [read_models.Source(MOVIE_MEMBERSHIP_SCOPE, owner_id)]
        sources.extend(read_models.Source('media', member.id) for member in members or ())
        revisions = await read_models.observe_sources(db, sources)
        payload = {'members': None if members is None else [member.index_row() for member in members],
                   'anime_ids': sorted(anime_ids)}
        # A builder gives foreground writes priority when a source is contested.
        await db.execute(text("SET LOCAL lock_timeout = '50ms'"))
        return await read_models.publish(db, key, revisions, payload)
