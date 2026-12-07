"""Prepared membership inputs for authorized list windows and compact indexes."""

import asyncio
import json
import logging
import os
from datetime import datetime

from sqlalchemy import literal, select, text
from sqlalchemy.exc import SQLAlchemyError

from core import game_profile_list, read_models, screen_list, screen_membership
from core.config import settings
from core.game_source_cache import session_factory
from models import GlobalSettings, MediaType, User


MOVIE_MEMBERSHIP_SCOPE = screen_membership.MOVIE
SERIES_MEMBERSHIP_SCOPE = screen_membership.SERIES
GAME_MEMBERSHIP_SCOPE = 'profile_game_membership'
MAX_PREPARED_MEMBERS = 1000
MAX_PREPARED_BYTES = 256 * 1024
_BUILDERS = 2
_pending = set()
_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
logger = logging.getLogger(__name__)


def enabled():
    return settings.profile_list_read_model is True or (
        settings.profile_list_read_model is None and os.getenv('PREVIEW_SLOT') == 'beta')


def indexed_enabled():
    return enabled() and (settings.profile_indexed_placements is True or (
        settings.profile_indexed_placements is None and os.getenv('PREVIEW_SLOT') == 'beta'))


def movie_key(owner_id):
    return read_models.DocumentKey(MOVIE_MEMBERSHIP_SCOPE, str(owner_id), 'index', 1)


def screen_key(owner_id, scope, progress):
    if scope == 'movie':
        return movie_key(owner_id)
    if scope == 'game':
        return read_models.DocumentKey(GAME_MEMBERSHIP_SCOPE, str(owner_id), 'index', 1)
    return read_models.DocumentKey('profile_screen_inputs', str(owner_id),
                                   f'{scope}:{"progress" if progress else "default"}', 1)


async def screen_members(db, background, owner_id, scope, *, progress, cap=None, placements=None, show_anime=None,
                         schedule_build=True, canonical=None):
    current = read_models.current_document(screen_key(owner_id, scope, progress)).subquery()
    if show_anime is not None and canonical is None:
        payload = await db.scalar(select(current.c.payload))
    else:
        visible = (select(GlobalSettings.id).where(GlobalSettings.id == 1, GlobalSettings.show_anime.is_(True)).exists()
                   if show_anime is None else literal(show_anime))
        query = select(visible, select(current.c.payload).scalar_subquery())
        if canonical is not None:
            query = query.add_columns(screen_membership.revision(owner_id))
        show_anime, payload, *revision = (await db.execute(query)).one()
        if canonical is not None:
            canonical.revision = revision[0]
    if payload is None:
        if schedule_build:
            background.add_task(_run_build, db.bind, owner_id, scope, progress)
        return show_anime, None
    if scope != 'movie':
        if (inputs := payload['inputs']) is None:
            return show_anime, None
        decoded = list(decode_inputs(inputs)) if canonical is not None else decode_inputs(inputs)
        if canonical is not None:
            canonical.rows = screen_list.canonical_rows(decoded, show_anime=show_anime)
        members = await screen_list.project_members(db, owner_id, decoded, show_anime=show_anime,
            progress=progress, cap=cap, placements=placements)
        return show_anime, members
    if (rows := payload['members']) is None:
        return show_anime, None
    excluded = set() if show_anime else set(payload['anime_ids'])
    if canonical is not None:
        canonical.rows = [(row[0], 'movie', row[2], row[3]) for row in rows if row[0] not in excluded]
    members = []
    for identifier, title, status, score, progress, updated, year, genres, favorite, _, _ in rows:
        if identifier in excluded:
            continue
        members.append(screen_list.Member(identifier, title, status, score, progress,
            datetime.fromisoformat(updated) if updated else None, year or '', genres, favorite, len(members)))
    return show_anime, members


async def game_members(db, background, owner_id):
    current = read_models.current_document(screen_key(owner_id, 'game', False)).subquery()
    payload = await db.scalar(select(current.c.payload))
    if payload is None:
        background.add_task(_run_build, db.bind, owner_id, 'game', False)
        return None
    return payload['rows']


def decode_inputs(inputs):
    for fields, data in inputs:
        fields[2] = MediaType(fields[2])
        fields[10] = datetime.fromisoformat(fields[10]) if fields[10] else None
        yield screen_list.MemberInput(*fields), data


async def _run_build(engine, owner_id, scope, progress):
    key = (engine, owner_id)
    if key in _pending or len(_pending) >= _BUILDERS:
        return
    _pending.add(key)
    try:
        async with asyncio.timeout(5):
            await build_membership(engine, owner_id, scope, progress)
    except (TimeoutError, SQLAlchemyError) as error:
        logger.warning('Profile %s list projection deferred for owner %s (%s)', scope, owner_id, type(error).__name__)
    finally:
        _pending.discard(key)


async def build_membership(engine, owner_id, scope, progress):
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
        key = screen_key(owner_id, scope, progress)
        if await read_models.read_document(db, key, allow_stale=False) is not None:
            return True
        if scope == 'movie':
            payload, sources = await movie_payload(db, owner_id)
        elif scope == 'game':
            rows = await game_profile_list.index_rows(db, owner_id, MAX_PREPARED_MEMBERS)
            payload = bounded_payload({'rows': rows}, {'rows': None})
            sources = [read_models.Source(GAME_MEMBERSHIP_SCOPE, owner_id)]
            sources.extend(read_models.Source('entity', row[0]) for row in rows or ())
        else:
            payload, sources = await screen_inputs_payload(db, owner_id, scope, progress)
        revisions = await read_models.observe_sources(db, sources)
        # A builder gives foreground writes priority when a source is contested.
        await db.execute(text("SET LOCAL lock_timeout = '50ms'"))
        return await read_models.publish(db, key, revisions, payload)


async def movie_payload(db, owner_id):
    anime_ids = set()
    members = await screen_list.members(db, owner_id, 'movie', progress=True,
        cap=MAX_PREPARED_MEMBERS, show_anime=True, anime_ids=anime_ids)
    sources = [read_models.Source(MOVIE_MEMBERSHIP_SCOPE, owner_id)]
    sources.extend(read_models.Source('media', member.id) for member in members or ())
    payload = {'members': None if members is None else [member.index_row() for member in members],
               'anime_ids': sorted(anime_ids)}
    return bounded_payload(payload, {'members': None}), sources


async def screen_inputs_payload(db, owner_id, scope, progress):
    inputs = await screen_list.member_inputs(db, owner_id, scope, progress=progress, cap=MAX_PREPARED_MEMBERS,
                                             include_anime=True)
    sources = [read_models.Source(SERIES_MEMBERSHIP_SCOPE, owner_id)]
    if scope == 'all':
        sources.append(read_models.Source(MOVIE_MEMBERSHIP_SCOPE, owner_id))
    if inputs is None:
        return {'inputs': None}, sources
    encoded = []
    for row, data in inputs:
        fields = list(row[:len(screen_list.MemberInput._fields)])
        fields[10] = row.updated_at.isoformat() if row.updated_at else None
        encoded.append((fields, data))
        sources.append(read_models.Source('media', row.id))
    return bounded_payload({'inputs': encoded}, {'inputs': None}), sources


def bounded_payload(payload, overflow):
    return overflow if len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_PREPARED_BYTES else payload
