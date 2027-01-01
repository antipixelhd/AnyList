"""Shared, clock-independent native series bindings and compact release facts."""

import asyncio
import logging
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.episode_release import EpisodeRelease
from core.game_source_cache import session_factory
from core.read_models import DocumentKey, Source, is_current, observe_sources, publish
from core.season_releases import parse_release_day
from core.tracking_metadata import SeriesReleaseRows, catalogue_episode_query, native_show_query
from models import Media, MediaType

logger = logging.getLogger(__name__)
_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_LIMIT = 2
_MAX_EPISODES = 10000
_scheduled = set()


def enabled():
    return True


def key(media_id):
    return DocumentKey('series_release', str(media_id), 'native', 1)


def _floor(release):
    return min(release.today, release.now.date() - timedelta(days=1)).isoformat()


def projection(show_id, rows, release):
    """Keep old positions and only the dates that can still change with the clock."""
    floor = _floor(release)
    baseline = defaultdict(list)
    transitions = []
    for season, number, value, imported in rows:
        day = parse_release_day(value)
        if imported or (day and day.isoformat() == value and value < floor):
            baseline[season].append(number)
        elif value is not None:
            # The legacy SQL compares the complete stored value, while the airing
            # rule accepts date prefixes. Leave unusual legacy values to that path.
            if not day or day.isoformat() != value:
                return {'show': show_id}
            transitions.append([season, number, value])
    return {'show': show_id, 'floor': floor, 'baseline': sorted(baseline.items()), 'transitions': transitions}


class PreparedReleaseRows(SeriesReleaseRows):
    def __init__(self, media, payload):
        super().__init__(media, show_id=payload['show'], binding_resolved=True)
        self.payload = payload
        self.ready = bool(payload.get('floor') and _floor(self.release) >= payload['floor'])
        if self.ready:
            self.released_counts = {season: len(numbers) for season, numbers in payload['baseline']}

    async def details(self, db):
        if not self.ready:
            return await super().details(db)
        # Overview uses identity only for release counts. Viewer watch data is
        # read independently for the actual episode rows in Seasons.
        return [(season, value, None, False, number) for season, number, value in self.payload['transitions']]

    async def positions(self, db):
        if not self.ready:
            return await super().positions(db)
        positions = [(season, number) for season, numbers in self.payload['baseline'] for number in numbers]
        released = [(season, number) for season, number, value in self.payload['transitions']
                    if self.release.is_released(value)]
        if released:
            positions.extend(released)
            positions.sort(key=lambda row: (row[0], row[1] is None, row[1] or 0))
        return positions


def schedule(background, engine, media_id):
    from core.rebuild_coalescer import coalescer, debounce_seconds

    if debounce_seconds() > 0:
        coalescer.schedule(
            'series_release',
            (id(engine), media_id),
            lambda: _run_build(engine, media_id),
        )
        return
    task = (engine, media_id)
    if task in _scheduled or len(_scheduled) >= _LIMIT:
        return
    _scheduled.add(task)
    background.add_task(_run_build, engine, media_id)


async def _run_build(engine, media_id):
    try:
        async with asyncio.timeout(5):
            await build(engine, media_id)
    except (TimeoutError, SQLAlchemyError) as error:
        logger.warning('Series release projection deferred for %s (%s)', media_id, type(error).__name__)
    finally:
        _scheduled.discard((engine, media_id))


async def build(engine, media_id):
    async with session_factory(engine).begin() as db:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        if not await db.scalar(_LOCK, {'namespace': 724178, 'id': media_id}):
            return False
        for slot in range(_LIMIT):
            if await db.scalar(_LOCK, {'namespace': 724179, 'id': slot}):
                break
        else:
            return False
        identity = key(media_id)
        if await is_current(db, identity):
            return True
        media = await db.get(Media, media_id)
        if not media or media.media_type != MediaType.series or not (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
            return False
        sources = {Source('series_release_media', media_id)}
        for provider in ('tmdb', 'tvdb'):
            if binding := getattr(media, f'{provider}_id'):
                sources.add(Source(f'series_release_{provider}', binding))
        show_query = native_show_query(media)
        show_id = await db.scalar(show_query) if show_query is not None else None
        rows = []
        if show_id is not None:
            sources.add(Source('series_release_episodes', show_id))
            query, imported = catalogue_episode_query(media, show_id=show_id)
            rows = (await db.execute(query.with_only_columns(Media.season_number, Media.episode_number,
                Media.release_date, imported).limit(_MAX_EPISODES + 1))).all()
        payload = projection(show_id, rows, EpisodeRelease(media.tvdb_air_schedule)) if len(rows) <= _MAX_EPISODES else {'show': show_id}
        observed = await observe_sources(db, sources)
        await db.execute(text("SET LOCAL lock_timeout = '100ms'"))
        return await publish(db, identity, observed, payload)
