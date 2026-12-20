"""Load and refresh complete regular-episode catalogues for tracked series."""
import asyncio
import weakref
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import httpx
from sqlalchemy import and_, desc, or_, select
from sqlalchemy.orm import load_only
from core import tmdb, tvdb
from core.descriptive_metadata import tvdb_fields, tmdb_fields
from core.episode_release import EpisodeRelease, tvdb_schedule
from core.identity import external_ids_from_tmdb
from core.tracking_episode_persistence import persist_tmdb_episodes, reconcile_native_episodes
from models import Media, Show
from models.base import MediaType
from models.tracking import TrackedEntry


FINAL_SHOW_STATUSES = {"Ended", "Canceled"}
EPISODE_DETAILS_VERSION = 1
_season_slots = weakref.WeakKeyDictionary()


async def fetch_tmdb_seasons(tmdb_id, seasons, api_key, *, include_specials=False, uncached=False):
    """Acquire complete seasons in order, with four shared provider reads per loop."""
    loop = asyncio.get_running_loop()
    reference = _season_slots.get(loop)
    slots = reference() if reference else None
    if slots is None:
        slots = asyncio.Semaphore(4)
        # A contended semaphore retains its loop; keep both sides weak so
        # closing a worker/test loop does not leave it alive through this map.
        _season_slots[loop] = weakref.ref(slots)

    async def fetch(season):
        async with slots:
            number = season['season_number']
            data = await tmdb.get_season(tmdb_id, number, api_key=api_key,
                                         **({'cache_ttl': None} if uncached else {}))
            episodes = data.get('episodes')
            if not isinstance(episodes, list) or len(episodes) != season.get('episode_count'):
                raise ValueError('Episode metadata is incomplete; try refreshing again later')
            if any(not e.get('id') or not e.get('episode_number') for e in episodes):
                raise ValueError('Episode identities are incomplete')
            return [(number, episode) for episode in episodes]

    tasks = [asyncio.create_task(fetch(season)) for season in seasons
        if isinstance(season.get('season_number'), int) and season['season_number'] >= (0 if include_specials else 1)]
    try:
        return [episode for batch in await asyncio.gather(*tasks) for episode in batch]
    finally:
        # Failed/cancelled catalogues must not leave page-owned acquisitions running.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def retain_episode_runtime(episode, data):
    """An incomplete catalogue response must not erase a recovered duration."""
    value = data.get('runtime')
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        episode.runtime = value


def native_show_query(media):
    data = media.tmdb_data or {}
    preferred = data.get('tracking_catalogue_provider') or data.get('source') or 'tmdb'
    providers = ('tvdb', 'tmdb') if preferred == 'tvdb' else ('tmdb', 'tvdb')
    terms = [getattr(Show, f'{provider}_id') == native for provider in providers
             if (native := getattr(media, f'{provider}_id'))]
    if not terms:
        return None
    query = select(Show.id).where(or_(*terms)).limit(1)
    return query.order_by(desc(terms[0]).nulls_last()) if len(terms) > 1 else query


def catalogue_episode_query(media, *, show_id=None):
    binding = show_id if show_id is not None else native_show_query(media)
    if binding is None:
        return None
    if show_id is None:
        binding = binding.scalar_subquery()
    imported_release = Media.tmdb_data["tracking_import_released"].as_boolean().is_(True)
    query = select(Media).where(
        Media.show_id == binding,
        Media.media_type == MediaType.episode,
        Media.season_number > 0,
    )
    catalogue_ids = (media.tmdb_data or {}).get('tracking_episode_ids')
    imported_ids = (media.tmdb_data or {}).get('tracking_import_episode_media_ids') or []
    if catalogue_ids is not None:
        provider = (media.tmdb_data or {}).get('tracking_catalogue_provider', 'tmdb')
        identity = Media.tvdb_id if provider == 'tvdb' else Media.tmdb_id
        query = query.where(or_(identity.in_(catalogue_ids), Media.id.in_(imported_ids), imported_release))
    return query.order_by(Media.season_number, Media.episode_number), imported_release


async def released_episodes(db, media, *, include_unreleased=False, positions_only=False,
                            release_details_only=False, release=None, show_id=None):
    """Read the same regular-episode catalogue for edits and reconciliation."""
    if media.media_type == MediaType.movie:
        return [media] if not media.release_date or media.release_date[:10] <= date.today().isoformat() else []
    catalogue = catalogue_episode_query(media, show_id=show_id)
    if catalogue is None:
        return []
    query, imported_release = catalogue
    release = release or EpisodeRelease(media.tvdb_air_schedule)
    released = release.sql_clause(Media.release_date, imported_release)
    if not include_unreleased:
        query = query.where(released)
    if positions_only:
        return (await db.execute(query.with_only_columns(Media.season_number, Media.episode_number))).all()
    if release_details_only:
        return (await db.execute(query.with_only_columns(
            Media.season_number, Media.release_date, Media.id, imported_release, Media.episode_number, released,
        ))).all()
    return (await db.execute(query)).scalars().all()


class SeriesReleaseRows:
    """Share release rows between airing and editor progress within one title response."""

    def __init__(self, media, *, show_id=None, binding_resolved=False):
        self.media = media
        self.release = EpisodeRelease(media.tvdb_air_schedule)
        self.rows = None
        self.show_id = show_id
        self.binding_resolved = binding_resolved
        self.released_counts = None

    async def details(self, db):
        if self.binding_resolved and self.show_id is None:
            return []
        if self.rows is None:
            self.rows = await released_episodes(db, self.media, include_unreleased=True,
                release_details_only=True, release=self.release, show_id=self.show_id)
        return self.rows

    async def positions(self, db):
        if self.binding_resolved and self.show_id is None:
            return []
        if self.rows is None:
            return await released_episodes(db, self.media, positions_only=True, release=self.release, show_id=self.show_id)
        return [(season, number) for season, _, _, _, number, released in self.rows if released]


async def episodes_missing_stills(db, media):
    catalogue = catalogue_episode_query(media)
    if catalogue is None:
        return []
    query, _ = catalogue
    still = Media.tmdb_data['still_path'].astext
    return (await db.scalars(query.where(
        or_(Media.poster_path.is_(None), Media.poster_path == ''), or_(still.is_(None), still == ''),
    ).options(load_only(Media.id, Media.tvdb_id, Media.season_number, Media.episode_number,
                        Media.poster_path, Media.release_date)))).all()


async def refresh_air_schedule(previous, tmdb_details, tvdb_api_key):
    tvdb_id, _ = external_ids_from_tmdb(tmdb_details)
    if not tvdb_id:
        return None
    retained = previous if previous and previous.get('tvdb_id') == tvdb_id else None
    if not tvdb_api_key:
        return retained
    try:
        async with asyncio.timeout(8):
            raw = await tvdb.get_series_airtime(tvdb_id, tvdb_api_key)
    except httpx.HTTPStatusError as exc:
        return None if exc.response.status_code == 404 else retained
    except (httpx.RequestError, TimeoutError, ValueError, KeyError, TypeError):
        return retained
    return tvdb_schedule(tvdb_id, raw) if isinstance(raw, dict) else retained


def airtime_cache_needs_refresh(media, show_status=None, now=None):
    data = media.tmdb_data or {}
    show_status = show_status or data.get('status')
    if (show_status in FINAL_SHOW_STATUSES or data.get('tracking_tvdb_airtime_checked')
            or getattr(media, 'tvdb_air_schedule', None)
            or data.get('tracking_catalogue_provider', 'tmdb') != 'tmdb'
            or not external_ids_from_tmdb(data)[0]):
        return False
    # Bring forward only an existing catalogue with an episode close to its
    # release boundary. Others gain airtime on their normal refresh.
    today = (now or datetime.now(timezone.utc)).date()
    dates = {(today + timedelta(days=offset)).isoformat() for offset in (-1, 0, 1)}
    for key in ('last_episode_to_air', 'next_episode_to_air'):
        episode = data.get(key)
        if isinstance(episode, dict) and episode.get('air_date') in dates:
            return True
    return False


def tracking_catalogue_is_fresh(media, show_status: str | None, now: datetime | None = None) -> bool:
    data = media.tmdb_data or {}
    if data.get('tracking_episode_details_version') != EPISODE_DETAILS_VERSION:
        return False
    value = data.get("tracking_catalogue_refreshed_at")
    if not value:
        return False
    try:
        refreshed_at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    if refreshed_at.tzinfo is None:
        refreshed_at = refreshed_at.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    max_age = timedelta(days=30) if show_status in FINAL_SHOW_STATUSES else timedelta(hours=20)
    if max_age.days == 0:
        dates = {(now.date() + timedelta(days=offset)).isoformat() for offset in range(-2, 4)}
        if any(isinstance(data.get(key), dict) and data[key].get('air_date') in dates
               for key in ('last_episode_to_air', 'next_episode_to_air')):
            max_age = timedelta(hours=4)
    return now - refreshed_at < max_age and not airtime_cache_needs_refresh(media, show_status, now)


async def hydrate_tracking_episodes(db, media, api_key=None, tvdb_api_key=None, *, force=False):
    if media.media_type != MediaType.series or not (media.tmdb_id or media.tvdb_id):
        raise ValueError('A series provider identity is required')
    # Serialize catalogue refreshes independently of any user's tracking state.
    media = await db.scalar(select(Media).where(Media.id == media.id).with_for_update()
                            .execution_options(populate_existing=True))
    show = await db.scalar(select(Show).where(Show.id == native_show_query(media).scalar_subquery()))
    from core.series_read_model import enabled
    migrate = enabled()
    previous = media.tmdb_data or {}
    if show and show.canonical_source == 'tvdb':
        if not show.tvdb_id or not tvdb_api_key:
            raise ValueError('A TVDB key is required to refresh this show in its original episode order')
        raw = await tvdb.get_series(show.tvdb_id, tvdb_api_key, cache_ttl=None)
        details = tvdb.format_series(raw)
        raw_episodes = await tvdb.get_series_episodes(show.tvdb_id, None, tvdb_api_key, season_type='official',
            cache_ttl=None, **({'complete': True} if migrate else {}))
        fetched = [tvdb.format_episode(item) for item in raw_episodes]
        if migrate:
            if any(type(item['season_number']) is not int or item['season_number'] < 0 for item in fetched):
                raise ValueError('Episode season identities are incomplete')
            media.tvdb_air_schedule = tvdb_schedule(show.tvdb_id, raw)
            return await _publish_tvdb_catalogue(db, media, show, details, fetched, previous)
        fetched = [item for item in fetched if (item.get('season_number') or 0) > 0]
        if any(not item.get('tvdb_id') or not item.get('episode_number') for item in fetched):
            raise ValueError('Episode identities are incomplete')
        positions = [(item['season_number'], item['episode_number']) for item in fetched]
        if len(set(positions)) != len(positions):
            raise ValueError('The provider returned duplicate episode positions')
        expected = {
            season['season_number']: season.get('episode_count')
            for season in details.get('seasons', [])
            if (season.get('season_number') or 0) > 0 and season.get('episode_count')
        }
        actual = {number: sum(item['season_number'] == number for item in fetched) for number in expected}
        if any(actual[number] != count for number, count in expected.items()):
            raise ValueError('Episode metadata is incomplete; try refreshing again later')
        existing = (await db.execute(select(Media).where(
            Media.show_id == show.id, Media.media_type == MediaType.episode,
        ))).scalars().all()
        by_tvdb = {episode.tvdb_id: episode for episode in existing if episode.tvdb_id}
        by_position = {(episode.season_number, episode.episode_number): episode for episode in existing}
        for data in fetched:
            position = (data['season_number'], data['episode_number'])
            episode = by_tvdb.get(data['tvdb_id']) or by_position.get(position)
            if episode and (episode.season_number, episode.episode_number) != position:
                raise ValueError('Episode numbering changed; existing watch history was preserved')
            if episode and episode.tvdb_id not in (None, data['tvdb_id']):
                raise ValueError('Episode identity changed; existing watch history was preserved')
            if episode is None:
                episode = Media(show_id=show.id, media_type=MediaType.episode,
                    tvdb_id=data['tvdb_id'], season_number=position[0], episode_number=position[1],
                    title=data.get('name') or f'Episode {position[1]}')
                db.add(episode)
            else:
                episode.tvdb_id = episode.tvdb_id or data['tvdb_id']
            episode.release_date = data.get('air_date')
            episode.title = data.get('name') or episode.title
            episode.poster_path = data.get('image_url') or episode.poster_path
            episode.overview = data.get('overview') or episode.overview
            retain_episode_runtime(episode, data)
        air_metadata = {key: details[key] for key in ('status', 'last_episode_to_air', 'next_episode_to_air') if key in details}
        media.status = details.get('status') or media.status
        media.tmdb_data = {**(media.tmdb_data or {}), **tvdb_fields(details, media.tmdb_data), **air_metadata, 'seasons': details.get('seasons', []),
            'tracking_episode_ids': [item['tvdb_id'] for item in fetched],
            'tracking_catalogue_provider': 'tvdb',
            'tracking_episode_details_version': EPISODE_DETAILS_VERSION,
            'tracking_catalogue_refreshed_at': datetime.now(timezone.utc).isoformat()}
        await db.flush()
        return len(fetched)
    if not media.tmdb_id or not api_key:
        raise ValueError('A TMDB key is required to refresh this show')
    details = await tmdb.get_show(media.tmdb_id, api_key=api_key, **({'cache_ttl': None} if force else {}))
    seasons = details.get('seasons')
    if not isinstance(seasons, list):
        raise ValueError('The provider did not return a complete season catalogue')
    # Fetch everything before persisting: one failed season must not make a
    # partial catalogue look like a complete show.
    if migrate:
        if details.get('id') not in (None, media.tmdb_id):
            raise ValueError('Provider returned a different show identity')
        numbers = [season.get('season_number') for season in seasons if isinstance(season, dict)]
        if len(set(numbers)) != len(seasons) or any(type(number) is not int or number < 0 for number in numbers):
            raise ValueError('Season identities are incomplete')
        if not numbers and previous.get('tracking_episode_ids'):
            if details.get('number_of_episodes') != 0:
                raise ValueError('The provider did not confirm empty season membership')
    fetched = await fetch_tmdb_seasons(media.tmdb_id, seasons, api_key, include_specials=migrate, uncached=force)
    media.tvdb_air_schedule = await refresh_air_schedule(media.tvdb_air_schedule, details, tvdb_api_key)
    if show is None:
        show = Show(tmdb_id=media.tmdb_id, title=media.title, canonical_source='tmdb')
        db.add(show)
        await db.flush()
    if migrate:
        await reconcile_native_episodes(db, show, 'tmdb', fetched, _prior_ids(previous, 'tmdb'))
        specials = [row['id'] for number, row in fetched if number == 0]
        fetched = [(number, row) for number, row in fetched if number > 0]
    else:
        await persist_tmdb_episodes(db, show.id, fetched)
    air_metadata = {key: details[key] for key in ('status', 'last_episode_to_air', 'next_episode_to_air') if key in details}
    if migrate:
        by_native = {episode['id']: (number, episode) for number, episode in fetched}
        by_position = {(number, episode['episode_number']): (number, episode) for number, episode in fetched}
        for key in ('last_episode_to_air', 'next_episode_to_air'):
            pointer = details.get(key) or {}
            candidate = (by_native.get(pointer.get('id')) if pointer.get('id') is not None
                         else by_position.get((pointer.get('season_number'), pointer.get('episode_number'))))
            if candidate:
                number, episode = candidate
                air_metadata[key] = {**pointer, 'season_number': number,
                    'episode_number': episode['episode_number'], 'air_date': episode.get('air_date')}
            else:
                air_metadata[key] = None
    media.status = details.get('status') or media.status
    media.tmdb_data = {**(media.tmdb_data or {}), **tmdb_fields(details, media.tmdb_data), **air_metadata, 'seasons': seasons,
        'tracking_episode_ids': [data['id'] for _, data in fetched],
        'tracking_episode_details_version': EPISODE_DETAILS_VERSION,
        'tracking_tvdb_airtime_checked': True,
        'tracking_catalogue_refreshed_at': datetime.now(timezone.utc).isoformat()}
    if migrate:
        media.tmdb_data = {**media.tmdb_data, 'tracking_catalogue_provider': 'tmdb',
                           'tracking_special_episode_ids': specials, 'number_of_episodes': len(fetched),
                           'number_of_seasons': sum(number > 0 for number in numbers)}
    await db.flush()
    return len(fetched)


def _prior_ids(previous, provider):
    if previous.get('tracking_catalogue_provider', 'tmdb') != provider:
        return []
    return (previous.get('tracking_episode_ids') or []) + (previous.get('tracking_special_episode_ids') or [])


async def _publish_tvdb_catalogue(db, media, show, details, fetched, previous):
    if details.get('tvdb_id') not in (None, show.tvdb_id):
        raise ValueError('Provider returned a different show identity')
    if any(not item['tvdb_id'] or type(item['episode_number']) is not int or item['episode_number'] < 1
           for item in fetched):
        raise ValueError('Episode identities are incomplete')
    counts = Counter(item['season_number'] for item in fetched)
    official = {season['season_number']: season for season in details.get('seasons', [])}
    if not official or counts.keys() - official.keys():
        raise ValueError('TVDB did not confirm official season membership')
    if any(season.get('episode_count') and not counts[number] for number, season in official.items()):
        raise ValueError('TVDB did not confirm an empty season')
    batches = [(row['season_number'], {**row, 'id': row['tvdb_id'], 'still_path': row['image_url']}) for row in fetched]
    await reconcile_native_episodes(db, show, 'tvdb', batches, _prior_ids(previous, 'tvdb'))
    release = EpisodeRelease(media.tvdb_air_schedule)
    dates = [(row['air_date'], row['season_number'], row['episode_number']) for row in fetched
             if row['season_number'] > 0 and row['air_date']]
    latest = max((pointer for pointer in dates if release.is_released(pointer[0])), default=None)
    upcoming = min((pointer for pointer in dates if not release.is_released(pointer[0])), default=None)

    def air_pointer(value):
        return dict(zip(('air_date', 'season_number', 'episode_number'), value)) if value else None

    premieres = {}
    for day, season, episode in dates:
        if episode == 1:
            premieres[season] = day
    media.status = details.get('status') or media.status
    media.tmdb_data = {**previous, **tvdb_fields(details, previous),
        'seasons': [{**season, 'episode_count': counts[number],
                     'air_date': premieres.get(number) or season.get('air_date')} for number, season in official.items()],
        'last_episode_to_air': air_pointer(latest), 'next_episode_to_air': air_pointer(upcoming),
        'number_of_episodes': sum(count for number, count in counts.items() if number > 0),
        'number_of_seasons': sum(number > 0 for number in official),
        'tracking_episode_ids': [row['tvdb_id'] for row in fetched if row['season_number'] > 0],
        'tracking_special_episode_ids': [row['tvdb_id'] for row in fetched if row['season_number'] == 0],
        'tracking_catalogue_provider': 'tvdb', 'tracking_episode_details_version': EPISODE_DETAILS_VERSION,
        'tracking_catalogue_refreshed_at': datetime.now(timezone.utc).isoformat()}
    await db.flush()
    return sum(count for number, count in counts.items() if number > 0)


async def refresh_tracked_catalogues(db, api_key, now: datetime | None = None, tvdb_api_key=None):
    """Refresh stale episode catalogues shared by any tracked series.

    Active shows refresh daily. Ended/canceled shows refresh monthly, but the
    daily show-metadata sweep changes a revived show's status first, making its
    catalogue immediately eligible in the same pass.
    """
    rows = (await db.execute(
        select(Media, Show)
        .join(TrackedEntry, TrackedEntry.media_id == Media.id)
        .outerjoin(Show, or_(
            and_(Media.tmdb_id.isnot(None), Show.tmdb_id == Media.tmdb_id),
            and_(Media.tvdb_id.isnot(None), Show.tvdb_id == Media.tvdb_id),
        ))
        .where(Media.media_type == MediaType.series, or_(Media.tmdb_id.isnot(None), Media.tvdb_id.isnot(None)))
        .order_by(Media.id)
    )).unique().all()
    stats = {"refreshed": 0, "episodes": 0, "skipped": 0, "failed": 0}
    for media, show in rows:
        if show is not None and show.canonical_source == "tvdb" and not tvdb_api_key:
            stats["skipped"] += 1
            continue
        if (show is None or show.canonical_source == "tmdb") and not api_key:
            stats["skipped"] += 1
            continue
        if tracking_catalogue_is_fresh(media, show.status if show else None, now):
            stats["skipped"] += 1
            continue
        try:
            async with db.begin_nested():
                if tvdb_api_key:
                    stats["episodes"] += await hydrate_tracking_episodes(
                        db, media, api_key, tvdb_api_key,
                    )
                else:
                    stats["episodes"] += await hydrate_tracking_episodes(db, media, api_key)
            stats["refreshed"] += 1
        except Exception:
            # A provider/season failure rolls back this title only; the existing
            # complete catalogue and watch history remain intact.
            stats["failed"] += 1
    await db.commit()
    return stats


async def refresh_tracked_tvdb_show_summaries(db, api_key, now: datetime | None = None):
    """Refresh TVDB-native season dates and artwork daily without episode fetches.

    The main show sweep is TMDB-backed. TVDB-only tracked shows need the same
    daily season-date/artwork refresh cadence so renewals and newly supplied
    season posters do not wait for the monthly final-show episode catalogue.
    """
    from core.season_releases import _metadata_timestamp

    now = now or datetime.now(timezone.utc)
    if not api_key:
        return {"refreshed": 0, "skipped": 0, "failed": 0}
    rows = (await db.execute(
        select(Show)
        .join(Media, or_(
            and_(Media.tmdb_id.is_not(None), Show.tmdb_id == Media.tmdb_id),
            and_(Media.tvdb_id.is_not(None), Show.tvdb_id == Media.tvdb_id),
        ))
        .join(TrackedEntry, TrackedEntry.media_id == Media.id)
        .where(Show.canonical_source == "tvdb", Show.tvdb_id.is_not(None))
    )).scalars().all()
    shows = {show.id: show for show in rows}.values()
    stats = {"refreshed": 0, "skipped": 0, "failed": 0}
    stale_after = timedelta(hours=20)
    semaphore = asyncio.Semaphore(10)

    async def refresh(show):
        metadata = show.tmdb_data if isinstance(show.tmdb_data, dict) else {}
        refreshed_at = _metadata_timestamp(metadata)
        if refreshed_at and now.replace(tzinfo=None) - refreshed_at < stale_after:
            stats["skipped"] += 1
            return
        async with semaphore:
            try:
                raw = await tvdb.get_series(show.tvdb_id, api_key, cache_ttl=None)
                details = tvdb.format_series(raw)
            except Exception:
                stats["failed"] += 1
                return
        show.title = details.get("title") or show.title
        show.original_title = details.get("original_title")
        show.overview = details.get("overview")
        show.poster_path = details.get("poster_path")
        show.backdrop_path = details.get("backdrop_path")
        show.status = details.get("status") or show.status
        show.first_air_date = details.get("first_air_date")
        show.last_air_date = details.get("last_air_date")
        show.tmdb_data = {
            **metadata,
            **tvdb_fields(details, metadata),
            "seasons": details.get("seasons", []),
            "genres": details.get("genres", []),
            "source": "tvdb",
            "refreshed_at": now.isoformat(),
        }
        stats["refreshed"] += 1

    await asyncio.gather(*(refresh(show) for show in shows))
    await db.commit()
    return stats
