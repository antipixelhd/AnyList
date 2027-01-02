"""Durable provider cursors and bounded reconciliation for local series."""

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert

from core import settings_store, tmdb, tvdb
from core.series_read_model import enabled
from core.tracking_metadata import FINAL_SHOW_STATUSES, hydrate_tracking_episodes, tracking_catalogue_is_fresh
from models import Media, MediaType, Show
from models.catalogue import MetadataSnapshot
from models.episode_order import EpisodeOrderMapping

log = logging.getLogger(__name__)
_CURSOR = 'series_change_cursor'
_QUEUE = 'series_change_pending'
_LOCK = text('SELECT pg_try_advisory_xact_lock(724164, :slot)')
_OVERLAP = 300
_TVDB_GAP_SECONDS = 24 * 3600
_MAX_TVDB_PAGES = 25


def _snapshot(kind, provider, identifier):
    return select(MetadataSnapshot).where(MetadataSnapshot.kind == kind,
        MetadataSnapshot.provider == provider, MetadataSnapshot.external_id == str(identifier))


async def _cursor(db, provider):
    start = insert(MetadataSnapshot).values(kind=_CURSOR, provider=provider, external_id='series', payload={})
    await db.execute(start.on_conflict_do_nothing(constraint='uq_catalogue_snapshot'))
    return await db.scalar(_snapshot(_CURSOR, provider, 'series').with_for_update())


async def _enqueue(db, media_ids, flags):
    if not media_ids:
        return
    entries = [dict(kind=_QUEUE, provider='tracking', external_id=str(identifier), coverage=flags)
               for identifier in sorted(media_ids)]
    statement = insert(MetadataSnapshot).values(entries)
    merged = MetadataSnapshot.coverage.op('||')(statement.excluded.coverage)
    if flags.get('tmdb'):
        merged = merged.op('||')(func.jsonb_build_object(
            'first_day', func.least(MetadataSnapshot.coverage['first_day'].astext, flags['first_day']),
            'last_day', func.greatest(MetadataSnapshot.coverage['last_day'].astext, flags['last_day'])))
    await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot',
        set_={'coverage': merged}))


async def _known_tvdb_episodes(db, native_ids):
    """Use stored episode identities to recover the old parent of a move/deletion."""
    if not native_ids:
        return {}
    series = Media.__table__.alias('series')
    parent = and_(series.c.media_type == MediaType.series,
                  or_(series.c.tmdb_id == Show.tmdb_id, series.c.tvdb_id == Show.tvdb_id),
                  series.c.tvdb_id.is_not(None))
    direct = select(Media.tvdb_id, series.c.tvdb_id.label('parent')).join(Show, Show.id == Media.show_id).join(
        series, parent).where(Media.media_type == MediaType.episode, Media.tvdb_id.in_(native_ids))
    mapped = select(EpisodeOrderMapping.tvdb_id, Media.tvdb_id.label('parent')).join(Media,
        Media.tmdb_id == EpisodeOrderMapping.series_tmdb_id).where(Media.media_type == MediaType.series,
        EpisodeOrderMapping.tvdb_id.in_(native_ids), Media.tvdb_id.is_not(None))
    return dict((await db.execute(direct.union(mapped))).all())


async def poll_tvdb(db, key, now):
    if not await db.scalar(_LOCK, {'slot': 0}):
        return None
    cursor = await _cursor(db, 'tvdb')
    payload = cursor.payload or {}
    cutoff = int(now.timestamp()) - 60
    previous = payload.get('since', cutoff - 3600)
    if previous >= cutoff:
        return 0
    gap = previous < cutoff - _TVDB_GAP_SECONDS
    # The daily native sweep already reconciles records after a provider gap.
    # Restart live polling at a small recent window and retain the evidence.
    since = (cutoff - 3600 if gap else previous) - _OVERLAP
    replay = {tuple(value) for value in payload.get('seen', [])}
    events = {}
    page = 0
    received = 0
    pages_fetched = 0
    while page is not None:
        if pages_fetched >= _MAX_TVDB_PAGES:
            # Window is too large for a single bounded poll; fall back to gap
            # recovery so the cursor advances instead of timing out forever.
            gap = True
            events.clear()
            break
        rows, next_page, total = await tvdb.episode_update_page(key, since, page)
        pages_fetched += 1
        received += len(rows)
        if not rows and next_page is not None:
            raise ValueError('TVDB returned an empty intermediate update page')
        if next_page is None and (type(total) is not int or received != total):
            raise ValueError('TVDB returned an incomplete episode updates window')
        for row in rows:
            stamp, native = row.get('timeStamp'), row.get('recordId')
            if type(stamp) is not int or type(native) is not int or native < 1:
                raise ValueError('TVDB episode event is missing its identity or timestamp')
            if since <= stamp <= cutoff:
                events[(stamp, native, row.get('methodInt'))] = row
        page = next_page
    active = {identity: row for identity, row in events.items() if identity not in replay}
    verified = await _known_tvdb_episodes(db, {identity[1] for identity in active})
    parents = {row['seriesId'] for row in active.values() if type(row.get('seriesId')) is int and row['seriesId'] > 0}
    parents.update(verified.values())
    if parents:
        by_parent = dict((await db.execute(select(Media.tvdb_id, Media.id).where(Media.media_type == MediaType.series,
            Media.tvdb_id.in_(parents)))).all())
        observed = set()
        for (_, native, method), row in active.items():
            parent = row.get('seriesId') or verified.get(native)
            if parent not in by_parent or native in observed or method == 3:
                continue
            observed.add(native)
            if len(observed) > 12:
                break
            try:
                evidence = await tvdb.get_episode_update(native, key)
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
            else:
                if isinstance(evidence, dict) and evidence.get('id') == native:
                    # The complete native catalogue remains the publication boundary.
                    destination = evidence.get('seriesId')
                    if type(destination) is int and destination > 0:
                        parents.add(destination)
        ids = set(await db.scalars(select(Media.id).where(Media.media_type == MediaType.series,
                                                         Media.tvdb_id.in_(parents))))
        await _enqueue(db, ids, {'native': True})
    if gap:
        await _enqueue(db, set(await db.scalars(select(Media.id).where(Media.media_type == MediaType.series,
            Media.tvdb_id.is_not(None), Media.tmdb_data['tracking_catalogue_refreshed_at'].astext.is_not(None)))),
            {'native': True})
    cursor.payload = {'since': cutoff, 'seen': [list(identity) for identity in events if identity[0] >= cutoff - _OVERLAP],
                      'recovered_gap': gap or payload.get('recovered_gap', False)}
    return len(active)


async def poll_tmdb(db, key, now):
    if not await db.scalar(_LOCK, {'slot': 1}):
        return None
    cursor = await _cursor(db, 'tmdb')
    payload = cursor.payload or {}
    yesterday = now.date() - timedelta(days=1)
    day = date.fromisoformat(payload.get('day', yesterday.isoformat()))
    gap = day < yesterday - timedelta(days=13)
    if gap:
        day = yesterday - timedelta(days=13)
    if day > yesterday:
        return 0
    page = 1 if gap else payload.get('page', 1)
    ids = set()
    for _ in range(12):
        result = await tmdb.series_change_page(day.isoformat(), page, key)
        rows, total = result.get('results'), result.get('total_pages')
        if not isinstance(rows, list) or type(total) is not int or result.get('page') != page:
            raise ValueError('TMDB did not return a complete changed-series page')
        if any(type(row.get('id')) is not int for row in rows) or not rows and page < total:
            raise ValueError('TMDB changed-series identities are incomplete')
        ids.update(row['id'] for row in rows)
        page += 1
        if page > total:
            break
    local = set(await db.scalars(select(Media.id).where(Media.media_type == MediaType.series, Media.tmdb_id.in_(ids))))
    await _enqueue(db, local, {'tmdb': True, 'first_day': day.isoformat(), 'last_day': day.isoformat()})
    if page > total:
        day += timedelta(days=1)
        page = 1
    cursor.payload = {'day': day.isoformat(), 'page': page,
                      'recovered_gap': gap or payload.get('recovered_gap', False)}
    return len(local)


async def tmdb_season_signals(native, first, last, key):
    first = max(first, (date.fromisoformat(last) - timedelta(days=13)).isoformat())
    result = await tmdb.series_change_history(native, first, last, key)
    changes = result.get('changes')
    if not isinstance(changes, list):
        raise ValueError('TMDB did not return series change history')
    seasons = set()
    for change in changes:
        if change.get('key') != 'season':
            continue
        for item in change.get('items') or []:
            data = item.get('value') or item.get('original_value') or {}
            if isinstance(data, dict) and type(data.get('season_id')) is int:
                seasons.add(data['season_id'])
    for season in sorted(seasons):
        try:
            history = await tmdb.series_change_history(season, first, last, key, season=True)
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                continue  # Native season membership confirms a possible deletion.
            raise
        if not isinstance(history.get('changes'), list):
            raise ValueError('TMDB did not return season change history')
    return bool(seasons or any(change.get('key') in ('season', 'episode', 'episode_still', 'status') for change in changes))


async def _near_air(db, now):
    data = Media.tmdb_data
    days = [(now.date() + timedelta(days=delta)).isoformat() for delta in range(-2, 4)]
    candidates = (await db.scalars(select(Media).where(Media.media_type == MediaType.series,
        or_(Media.status.is_(None), Media.status.not_in(FINAL_SHOW_STATUSES)),
        data['tracking_catalogue_refreshed_at'].astext.is_not(None),
        or_(*(data[key]['air_date'].astext.in_(days) for key in ('last_episode_to_air', 'next_episode_to_air')))
        ))).all()
    await _enqueue(db, {media.id for media in candidates if not tracking_catalogue_is_fresh(media, media.status, now)},
                   {'native': True})


async def _drain_one(db, api_key, tvdb_key, now):
    from core.series_tmdb_fields import refresh_tmdb_fields

    stamp = now.replace(tzinfo=None)
    job = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider == 'tracking',
        MetadataSnapshot.kind == _QUEUE,
        or_(MetadataSnapshot.next_attempt_at.is_(None), MetadataSnapshot.next_attempt_at <= stamp)
        ).order_by(MetadataSnapshot.next_attempt_at.nulls_first(), MetadataSnapshot.id).limit(1)
        .with_for_update(skip_locked=True))
    if job is None:
        return False
    media = await db.get(Media, int(job.external_id))
    if not media or media.media_type != MediaType.series:
        await db.delete(job)
        return True
    flags = dict(job.coverage)
    errors = []
    if flags.get('tmdb'):
        try:
            async with asyncio.timeout(90), db.begin_nested():
                if not api_key:
                    raise ValueError('TMDB credential unavailable')
                from core.tracking_metadata import native_show_query
                query = native_show_query(media)
                show = await db.scalar(select(Show).where(Show.id == query.scalar_subquery())) if query is not None else None
                await refresh_tmdb_fields(db, media, show, api_key)
                if await tmdb_season_signals(media.tmdb_id, flags['first_day'], flags['last_day'], api_key):
                    if not show or show.canonical_source == 'tmdb':
                        flags['native'] = True
        except Exception as error:
            errors.append(type(error).__name__)
        else:
            for key in ('tmdb', 'first_day', 'last_day'):
                flags.pop(key)
    if flags.get('native'):
        try:
            async with asyncio.timeout(90), db.begin_nested():
                # The TMDB subtransaction may have expired this ORM reference.
                media = await db.get(Media, int(job.external_id), populate_existing=True)
                await hydrate_tracking_episodes(db, media, api_key, tvdb_key, force=True)
        except Exception as error:
            errors.append(type(error).__name__)
        else:
            flags.pop('native')
    if errors:
        job.coverage = flags
        job.attempts += 1
        job.error_code = errors[0]
        job.next_attempt_at = stamp + timedelta(minutes=min(360, 10 * 2 ** min(job.attempts, 6)))
        log.warning('Series metadata check deferred for %s (%s)', job.external_id, ', '.join(errors))
    else:
        await db.delete(job)
    return True


async def scheduler():
    if not enabled():
        return
    from db import AsyncSessionLocal

    await asyncio.sleep(180)
    while True:
        from core.headroom import headroom_gate
        if not headroom_gate.allows("fast_lane"):
            await asyncio.sleep(120)
            continue
        now = datetime.now(timezone.utc)
        try:
            async with AsyncSessionLocal() as db:
                config = await settings_store.get_global_settings(db)
                tmdb_key = settings_store.get_server_tmdb_key(config)
                tvdb_key, pin = settings_store.get_server_tvdb_credentials(config)
                tvdb.set_subscriber_pin(tvdb_key, pin)
            for poll, key in ((poll_tvdb, tvdb_key), (poll_tmdb, tmdb_key)):
                if key:
                    try:
                        async with AsyncSessionLocal.begin() as db:
                            async with asyncio.timeout(90):
                                await poll(db, key, now)
                    except Exception as error:
                        log.warning('Series change feed deferred (%s, %s)', poll.__name__, type(error).__name__)
            async with AsyncSessionLocal.begin() as db:
                if await db.scalar(_LOCK, {'slot': 2}):
                    await _near_air(db, now)
            for _ in range(12):
                async with AsyncSessionLocal.begin() as db:
                    if not await _drain_one(db, tmdb_key, tvdb_key, now):
                        break
        except Exception as error:
            log.warning('Series change scheduler deferred (%s)', type(error).__name__)
        await asyncio.sleep(3600)
