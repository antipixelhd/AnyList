"""Local, native-order series and season projections for the tracking page."""

import asyncio
import logging

from collections import defaultdict

from sqlalchemy import func, literal_column, select, text, true
from sqlalchemy.exc import SQLAlchemyError

from core import movie_read_model, series_release_index
from core.episode_release import EpisodeRelease
from core.game_source_cache import session_factory
from core.read_models import (DocumentKey, Source, available_document, current_document, current_variants_lateral,
                              observe_sources, publish, read_current_variants)
from core.screen_primary import series_airing
from core.tracking_metadata import native_show_query
from models import Media, MediaType, WatchEvent

logger = logging.getLogger(__name__)
_SEASON_NAMESPACE = 'series_season'
_VERSION = 1
_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_scheduled = set()
PARENT_VERSION = literal_column('media.xmin::text')


def enabled():
    return True


async def read(db, media_id, authorize):
    key = movie_read_model.screen_key(media_id, MediaType.series)
    return await available_document(db, key, authorize=authorize, enabled=True, allow_stale=False)


_DEFAULT_READ = read


async def unpack(db, media, document, *, release_rows=None):
    details, primary, status, artwork = movie_read_model.unpack(document)
    primary = {**primary, 'series_airing': await series_airing(db, media, primary['release_status'],
        document.payload['airing_fallback'], release_rows=release_rows)}
    return details, primary, status, artwork


async def _episode_rows(db, show_id, seasons):
    data = Media.tmdb_data
    query = select(Media.id, Media.season_number, Media.episode_number, Media.tmdb_id, Media.tvdb_id, Media.title,
        Media.release_date, Media.runtime, Media.poster_path, data['still_path'].astext.label('still_path'),
        (data['tracking_import_released'].as_boolean().is_(True)).label('imported')).where(
        Media.show_id == show_id, Media.media_type == MediaType.episode, Media.season_number.in_(seasons),
    ).order_by(Media.season_number, Media.episode_number, Media.id)
    grouped = defaultdict(list)
    for row in await db.execute(query):
        grouped[row.season_number].append({
            'id': row.id, 'episode_number': row.episode_number, 'title': row.title,
            'air_date': row.release_date, 'runtime': row.runtime, 'image': row.poster_path or row.still_path,
            'tmdb_id': row.tmdb_id, 'tvdb_id': row.tvdb_id, 'imported': row.imported,
        })
    return grouped


def _schedule_seasons(background_tasks, engine, show_id, seasons):
    from core.rebuild_coalescer import coalescer, debounce_seconds

    if debounce_seconds() > 0:
        coalescer.schedule(
            'series_seasons',
            (id(engine), show_id),
            lambda: _build_seasons(engine, show_id, seasons),
        )
        return
    task = (engine, show_id)
    if task in _scheduled or len(_scheduled) >= 2:
        return
    _scheduled.add(task)
    background_tasks.add_task(_build_seasons, engine, show_id, seasons)


async def _build_seasons(engine, show_id, seasons):
    try:
        async with asyncio.timeout(5), session_factory(engine).begin() as db:
            await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
            if not await db.scalar(_LOCK, {'namespace': 724162, 'id': show_id}):
                return
            for slot in range(2):
                if await db.scalar(_LOCK, {'namespace': 724163, 'id': slot}):
                    break
            else:
                return
            current = await read_current_variants(db, _SEASON_NAMESPACE, str(show_id), _VERSION, map(str, seasons))
            missing = set(seasons) - {int(number) for number in current}
            if not missing:
                return
            rows = await _episode_rows(db, show_id, missing)
            for number in sorted(missing):
                key = DocumentKey(_SEASON_NAMESPACE, str(show_id), str(number), _VERSION)
                sources = await observe_sources(db, [Source('series_episode_rows', (show_id << 32) + number)])
                await publish(db, key, sources, {'episodes': rows[number]})
    except (TimeoutError, SQLAlchemyError) as error:
        logger.warning('Season projection deferred for %s (%s)', show_id, type(error).__name__)
    finally:
        _scheduled.discard((engine, show_id))


async def prepared_seasons(db, media, version):
    """Use the same SQL snapshot for the parent binding and each independently current season."""
    from core import read_model_ram

    numbers = _season_numbers((media.tmdb_data or {}).get('seasons', []))
    manifest_key = series_release_index.key(media.id)

    # Zero-TOAST RAM fast path when LISTEN push-invalidation is live for this scope.
    if read_model_ram.enabled():
        push_manifest = read_model_ram.get_push_fresh_document(
            db, manifest_key.namespace, manifest_key.identity, manifest_key.variant, manifest_key.schema_version,
        )
        if push_manifest is not None and not push_manifest[2]:
            m_payload = push_manifest[0]
            show_id = m_payload.get('show')
            season_rows: dict[int, list] = {}
            all_warm = not numbers or show_id is None
            if numbers and show_id is not None:
                all_warm = True
                for num in numbers:
                    s_hit = read_model_ram.get_push_fresh_document(db, _SEASON_NAMESPACE, str(show_id), str(num), _VERSION)
                    if s_hit is None or s_hit[2]:
                        all_warm = False
                        break
                    season_rows[num] = s_hit[0]['episodes']
            if all_warm:
                # Confirm parent Media xmin still matches this request's snapshot.
                still_current = await db.scalar(select(Media.id).where(Media.id == media.id, PARENT_VERSION == version))
                if still_current is not None:
                    return m_payload, season_rows, True
                return None

    manifest = current_document(manifest_key).subquery('release_index')
    query = select(manifest.c.payload, manifest.c.revision).where(select(Media.id).where(
        Media.id == media.id, PARENT_VERSION == version).exists())
    if not numbers:
        row = (await db.execute(query)).one_or_none()
        if row is not None:
            payload, m_rev = row
            if read_model_ram.enabled():
                read_model_ram.put_document(
                    db, manifest_key.namespace, manifest_key.identity, manifest_key.variant, manifest_key.schema_version,
                    payload=payload, revision=m_rev, stale=False,
                )
            return payload, {}, True
        return None
    seasons = current_variants_lateral(_SEASON_NAMESPACE, "(release_index.payload ->> 'show')", _VERSION, map(str, numbers))
    episodes = (select(
        func.jsonb_object_agg(seasons.c.variant, seasons.c.payload['episodes']).label('payloads'),
        func.jsonb_object_agg(seasons.c.variant, seasons.c.revision).label('revisions'),
    ).select_from(seasons).lateral())
    # Keep one release payload on the wire even for series with many seasons.
    row = (await db.execute(
        query.select_from(manifest.join(episodes, true())).add_columns(episodes.c.payloads, episodes.c.revisions)
    )).one_or_none()
    if row is not None:
        payload, m_rev, current, rev_map = row
        season_rows = {int(number): rows for number, rows in (current or {}).items()}
        if read_model_ram.enabled():
            read_model_ram.put_document(
                db, manifest_key.namespace, manifest_key.identity, manifest_key.variant, manifest_key.schema_version,
                payload=payload, revision=m_rev, stale=False,
            )
            show_id = payload.get('show')
            if show_id is not None and rev_map:
                for number, ep_rows in season_rows.items():
                    s_rev = rev_map.get(str(number))
                    if s_rev is not None:
                        read_model_ram.put_document(
                            db, _SEASON_NAMESPACE, str(show_id), str(number), _VERSION,
                            payload={'episodes': ep_rows}, revision=int(s_rev), stale=False,
                        )
        return payload, season_rows, payload['show'] is None or season_rows.keys() == numbers
    return None


def _season_numbers(summaries):
    return {row['season_number'] for row in summaries if isinstance(row.get('season_number'), int)
            and row['season_number'] > 0}


async def seasons(db, media, viewer, *, include_episodes, background_tasks=None, season_inputs=None, release=None):
    metadata = media.tmdb_data or {}
    summaries = metadata.get('seasons', [])
    numbers = _season_numbers(summaries)
    rows = {}
    if include_episodes and numbers:
        if season_inputs is not None:
            show_id, prepared_rows = season_inputs
        else:
            query = native_show_query(media)
            show_id = await db.scalar(query) if query is not None else None
            prepared_rows = None
        if show_id:
            if prepared_rows is not None:
                rows = prepared_rows
            elif background_tasks is not None:
                documents = await read_current_variants(db, _SEASON_NAMESPACE, str(show_id), _VERSION, map(str, numbers))
                rows = {int(number): document.payload['episodes'] for number, document in documents.items()}
            missing = numbers - rows.keys()
            if missing:
                rows.update(await _episode_rows(db, show_id, missing))
                if background_tasks is not None:
                    _schedule_seasons(background_tasks, db.bind, show_id, missing)
    native_ids = metadata.get('tracking_episode_ids')
    native_ids = set(native_ids) if native_ids is not None else None
    imported_ids = set(metadata.get('tracking_import_episode_media_ids') or [])
    provider_field = 'tvdb_id' if metadata.get('tracking_catalogue_provider') == 'tvdb' else 'tmdb_id'
    visible = {number: [row for row in season if native_ids is None or row[provider_field] in native_ids
                        or row['id'] in imported_ids or row['imported']] for number, season in rows.items()}
    watched = set()
    if viewer and visible:
        ids = [row['id'] for season in visible.values() for row in season]
        if ids:
            watched = set(await db.scalars(select(WatchEvent.media_id).where(
                WatchEvent.user_id == viewer.id, WatchEvent.media_id.in_(ids), WatchEvent.completed.is_(True))))
    release = release or EpisodeRelease(media.tvdb_air_schedule)
    result = []
    for summary in summaries:
        episodes = []
        for row in visible.get(summary.get('season_number'), ()):
            air_date = row['air_date']
            air_at = release.air_at(air_date)
            episodes.append({field: row[field] for field in ('id', 'episode_number', 'title', 'air_date', 'runtime', 'image')}
                | {'air_at': air_at.isoformat() if air_at else None, 'watched': row['id'] in watched,
                   'released': release.is_released(air_date, row['imported'])})
        complete = include_episodes and metadata.get('tracking_catalogue_refreshed_at')
        result.append({**summary, 'episodes': episodes,
            'released_count': sum(row['released'] for row in episodes) if complete else None,
            'watched_count': sum(row['watched'] and row['released'] for row in episodes)})
    return result
