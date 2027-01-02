"""Bounded profile rows and compact membership for movie and series lists."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Literal, NamedTuple

from sqlalchemy import Integer, String, and_, any_, case, column, func, literal, or_, select, true, values
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import aliased

from core import list_categories, screen_list_facts, screen_membership, season_completion, season_releases, tracking_projection
from core.episode_release import EpisodeRelease
from core.tracking_access import anime_is_visible
from core.tracking_rules import effective_score
from models import Collection, CollectionFile, Media, MediaServerConnection, Rating, Show, ShowEpisodePosition, WatchEvent
from models.base import CollectionSource, MediaType
from models.seasons import SeasonTracking, SeriesSeason
from models.streaming_library import StreamingLibraryIntent
from models.tracking import MediaFavorite, TrackedEntry

ScreenScope = Literal['movie', 'series', 'all']
SCREEN_STATUSES = tuple(category[0] for category in list_categories.DEFINITIONS['screen'])
STATUS_ORDER = {value: index for index, value in enumerate(SCREEN_STATUSES)}
ROW_FIELDS = frozenset(('id', 'type', 'title', 'original_title', 'tagline', 'poster', 'backdrop', 'backdrop_fallbacks', 'background_status', 'year', 'genres', 'release_date',
    'status', 'rating_mode', 'score', 'progress', 'favorite', 'rewatch_count', 'updated_at', 'notes',
    'released_episodes', 'season_position', 'progress_positions', 'editor_progress', 'new_seasons', 'new_episodes',
    'availability_dot', 'availability_reason', 'entry', 'editor_library', 'has_season_ratings',
    'list_id', 'series_title', 'series_poster', 'list_season', 'completed_seasons_only', 'detached_season'))


def membership(user_id, scope: ScreenScope, columns):
    return select(*columns).select_from(TrackedEntry).join(Media, Media.id == TrackedEntry.media_id).outerjoin(
        MediaFavorite, (MediaFavorite.user_id == TrackedEntry.user_id) & (MediaFavorite.media_id == Media.id)
    ).where(TrackedEntry.user_id == user_id, Media.media_type.in_(
        [MediaType.movie, MediaType.series] if scope == 'all' else [MediaType(scope)]
    ))


class EpisodeHistoryRow(NamedTuple):
    id: int
    tmdb_id: int | None
    tvdb_id: int | None
    season_number: int | None
    episode_number: int | None
    release_date: str | None
    imported: bool | None
    watched: bool


# Bounded in-process RAM cache for immutable public episode catalog slices,
# keyed by (db_scope, provider, tracking_catalogue_refreshed_at, count, first, last).
# Only active when ANYLIST_RAM_BUDGET_MB is enabled (disabled in unit tests).
_EPISODE_CATALOG_CACHE: dict[tuple, tuple[float, tuple[EpisodeHistoryRow, ...]]] = {}
_EPISODE_CATALOG_MAX = 512
_EPISODE_CATALOG_TTL = 300.0


def clear_episode_catalog_cache() -> None:
    _EPISODE_CATALOG_CACHE.clear()


def _episode_catalog_key(scope: str | None, data: dict) -> tuple | None:
    if scope is None:
        return None
    refreshed_at = data.get('tracking_catalogue_refreshed_at')
    ids = data.get('tracking_episode_ids') or []
    if not refreshed_at or not ids or data.get('tracking_import_episode_media_ids'):
        return None
    provider = 'tvdb' if data.get('tracking_catalogue_provider') == 'tvdb' else 'tmdb'
    return (scope, provider, str(refreshed_at), len(ids), ids[0], ids[-1])


async def episode_history(db, user_id, metadata):
    """Read just episode identity, position, release and watch evidence once per batch."""
    import time
    from core import read_model_ram

    use_cache = read_model_ram.enabled()
    scope = read_model_ram.db_scope(db) if use_cache else None
    if use_cache:
        fn = getattr(db, 'in_nested_transaction', None)
        try:
            if callable(fn) and fn():
                use_cache = False
        except Exception:
            pass

    now_mono = time.monotonic()
    cached_rows: list[EpisodeHistoryRow] = []
    uncached_items: list[tuple[tuple | None, dict]] = []
    tmdb_ids, tvdb_ids, imported_ids = set(), set(), set()

    for data in metadata:
        key = _episode_catalog_key(scope, data) if use_cache else None
        hit = _EPISODE_CATALOG_CACHE.get(key) if key is not None else None
        if hit is not None and now_mono < hit[0]:
            cached_rows.extend(hit[1])
            continue
        uncached_items.append((key, data))
        ids = data.get('tracking_episode_ids') or []
        (tvdb_ids if data.get('tracking_catalogue_provider') == 'tvdb' else tmdb_ids).update(ids)
        imported_ids.update(data.get('tracking_import_episode_media_ids') or [])

    fetched_rows: list[EpisodeHistoryRow] = []
    filters = [column == any_(literal(list(ids), type_=ARRAY(Integer))) for column, ids in (
        (Media.tmdb_id, tmdb_ids), (Media.tvdb_id, tvdb_ids), (Media.id, imported_ids)) if ids]
    if filters:
        imported = Media.tmdb_data['tracking_import_released'].as_boolean()
        raw_rows = (await db.execute(
            select(Media.id, Media.tmdb_id, Media.tvdb_id, Media.season_number,
                   Media.episode_number, Media.release_date, imported.label('imported'))
            .where(Media.media_type == MediaType.episode, Media.season_number > 0,
                   or_(Media.release_date.is_not(None), imported.is_(True)),
                   or_(*filters))
        )).all()
        fetched_rows = [
            EpisodeHistoryRow(row.id, row.tmdb_id, row.tvdb_id, row.season_number,
                              row.episode_number, row.release_date, row.imported, False)
            for row in raw_rows
        ]
        if use_cache and fetched_rows:
            by_tmdb: dict[int, list[EpisodeHistoryRow]] = {}
            by_tvdb: dict[int, list[EpisodeHistoryRow]] = {}
            for r in fetched_rows:
                if r.tmdb_id is not None:
                    by_tmdb.setdefault(r.tmdb_id, []).append(r)
                if r.tvdb_id is not None:
                    by_tvdb.setdefault(r.tvdb_id, []).append(r)
            expires = now_mono + _EPISODE_CATALOG_TTL
            for key, data in uncached_items:
                if key is None:
                    continue
                lookup = by_tvdb if data.get('tracking_catalogue_provider') == 'tvdb' else by_tmdb
                per_series = tuple(
                    r for ident in (data.get('tracking_episode_ids') or [])
                    for r in lookup.get(ident, ())
                )
                if len(_EPISODE_CATALOG_CACHE) >= _EPISODE_CATALOG_MAX:
                    _EPISODE_CATALOG_CACHE.pop(next(iter(_EPISODE_CATALOG_CACHE)))
                _EPISODE_CATALOG_CACHE[key] = (expires, per_series)

    all_public = cached_rows + fetched_rows if (cached_rows and fetched_rows) else (cached_rows or fetched_rows)
    if not all_public:
        return episode_history_index(())
    watched_ids = set(await db.scalars(
        select(WatchEvent.media_id)
        .where(WatchEvent.user_id == user_id, WatchEvent.completed.is_(True))
        .distinct()
    ))
    if not watched_ids:
        return episode_history_index(all_public)
    rows = [
        row._replace(watched=True) if row.id in watched_ids else row
        for row in all_public
    ]
    return episode_history_index(rows)


def episode_history_query(user_id):
    imported = Media.tmdb_data['tracking_import_released'].as_boolean()
    watched = select(WatchEvent.id).where(WatchEvent.user_id == user_id, WatchEvent.media_id == Media.id,
        WatchEvent.completed.is_(True)).exists()
    return (select(Media.id, Media.tmdb_id, Media.tvdb_id, Media.season_number,
        Media.episode_number, Media.release_date, imported.label('imported'), watched.label('watched'))
        .where(Media.media_type == MediaType.episode, Media.season_number > 0,
               or_(Media.release_date.is_not(None), imported.is_(True))))


def episode_history_index(rows):
    by_id, by_tmdb, by_tvdb = {}, {}, {}
    for row in rows:
        by_id[row.id] = row
        if row.tmdb_id is not None:
            by_tmdb.setdefault(row.tmdb_id, []).append(row)
        if row.tvdb_id is not None:
            by_tvdb.setdefault(row.tvdb_id, []).append(row)

    def episodes(data):
        provider = by_tvdb if data.get('tracking_catalogue_provider') == 'tvdb' else by_tmdb
        matched = {row.id: row for identifier in data.get('tracking_episode_ids') or []
            for row in provider.get(identifier, ())}
        matched.update({identifier: by_id[identifier] for identifier in data.get('tracking_import_episode_media_ids') or []
            if identifier in by_id})
        return matched.values()

    return episodes


def released_episodes(episodes, release):
    return [row for row in episodes if release.is_released(row.release_date, row.imported)]


async def completed_movies(db, user_id, ids):
    return set(await db.scalars(select(WatchEvent.media_id).where(WatchEvent.user_id == user_id,
        WatchEvent.media_id == any_(literal(ids, type_=ARRAY(Integer))), WatchEvent.completed.is_(True)).distinct())) if ids else set()


def window_card_overlays(query, user_id, scope, owner, *, library_rows=True):
    if scope != 'series':
        completed = select(WatchEvent.id).where(WatchEvent.user_id == user_id,
            WatchEvent.media_id == Media.id, WatchEvent.completed.is_(True)).exists()
        query = query.add_columns(((Media.media_type == MediaType.movie) & completed).label('movie_completed'))
    if owner:
        available = select(MediaServerConnection.id).where(MediaServerConnection.user_id == user_id,
            MediaServerConnection.type.in_(('stremio', 'nuvio', 'jellyfin'))).exists()
        intent = select(StreamingLibraryIntent.desired).where(StreamingLibraryIntent.user_id == user_id,
            StreamingLibraryIntent.media_id == Media.id).scalar_subquery()
        observed = select(Collection.media_id).join(CollectionFile, CollectionFile.collection_id == Collection.id).where(
            Collection.user_id == user_id, Collection.media_id == Media.id,
            (CollectionFile.source.in_((CollectionSource.stremio, CollectionSource.nuvio)) | CollectionFile.library_member.is_(True)),
            CollectionFile.connection_id.is_not(None)).exists()
        query = query.add_columns(available.label('library_available'),
            case((and_(library_rows, available), func.coalesce(intent, observed)), else_=False).label('library_desired'))
    return query


async def rows_for_profile(db, user_id, viewer, owner, scope: ScreenScope, ids=None, placements=None, *,
                           show_anime=None, status=None):
    query = membership(user_id, scope, (TrackedEntry, Media, MediaFavorite.media_id))
    inline_overlays = ids is not None or status is not None
    if not owner:
        rated = select(Rating.id).where(Rating.user_id == user_id, Rating.media_id == Media.id,
            Rating.season_number > 0, Rating.rating > 0).exists()
        query = query.add_columns(rated.label('has_season_ratings'))
    if ids is not None:
        if not ids:
            return []
        query = query.where(Media.id.in_({media_id_for_row(identifier) for identifier in ids}))
    if status is not None:
        query = query.where(TrackedEntry.status == status)
    if inline_overlays:
        query = window_card_overlays(query, user_id, scope, owner)
    loaded = (await db.execute(query.order_by(Media.title, Media.id))).all()
    if show_anime is None:
        show_anime = await anime_is_visible(db)
    if not show_anime:
        loaded = [row for row in loaded if not tracking_projection.is_anime(row[1])]
    if not inline_overlays:
        watched_movies = await completed_movies(db, user_id, [row[1].id for row in loaded if row[1].media_type == MediaType.movie])
    else:
        watched_movies = {row[1].id for row in loaded if row.movie_completed} if scope != 'series' else set()
    history = await episode_history(db, user_id, [row[1].tmdb_data or {} for row in loaded if row[1].media_type == MediaType.series])
    today = date.today()
    entries = [profile_entry(row[0], row[1], row[2], owner, history(row[1].tmdb_data or {}),
                             row[1].id in watched_movies, False if owner else row.has_season_ratings, today)
               for row in loaded]
    if owner:
        from core.tracking_editor import apply_editor_context, attach_editor_context
        if not inline_overlays:
            await attach_editor_context(db, viewer, entries, media_rows=[row[1] for row in loaded],
                tracked_rows={media.id: (tracked, favorite is not None) for tracked, media, favorite in loaded})
        else:
            for entry, row in zip(entries, loaded):
                tracked, media, favorite = row[:3]
                apply_editor_context(entry, media, tracked, favorite is not None, available=row.library_available,
                                     desired=row.library_desired, include_background=True)
        for entry in entries:
            if entry['type'] == 'series' and entry['entry']:
                entry['entry'].update(progress=entry['progress'], season_position=entry.get('season_position'))
    if ids is None:
        return entries
    if placements is None:
        candidates = [(media.id, tracked, media.tmdb_data or {}, media.tvdb_air_schedule) for tracked, media, *_ in loaded
                      if media.media_type == MediaType.series and (can_detach(tracked) or tracked.progress > 0)]
        placements = await series_placements(db, user_id, candidates, history=history)
    detached_ids = {identifier for identifier in ids if identifier < 0}
    season_display = await displayed_seasons(db, [
        (media, season) for _, media, *_ in loaded if (placement := placements.get(media.id))
        for season, _ in placement.active if season_row_id(media.id, season.number) in detached_ids
    ], history)
    last_unwatched_season = {media.id: max((episode.season_number for episode in
        released_episodes(history(media.tmdb_data or {}), EpisodeRelease(media.tvdb_air_schedule))
        if not episode.watched), default=0) for _, media, *_ in loaded if media.id in placements}
    return present_window_rows(entries, ids, placements, season_display, last_unwatched_season)


async def home_progress(db, viewer):
    show_anime = await anime_is_visible(db)
    entries = await rows_for_profile(db, viewer.id, viewer, True, 'series', show_anime=show_anime, status='watching')
    movies = (select().select_from(TrackedEntry).join(Media, Media.id == TrackedEntry.media_id)
              .where(TrackedEntry.user_id == viewer.id, TrackedEntry.status == 'watching',
                     Media.media_type == MediaType.movie))
    if show_anime:
        movie_count = await db.scalar(movies.add_columns(func.count()))
    else:
        keys = ('genres', 'origin_country', 'production_countries', 'original_language')
        rows = (await db.execute(movies.add_columns(*(Media.tmdb_data[key].label(key) for key in keys)))).mappings()
        movie_count = sum(not tracking_projection.is_anime_data(row) for row in rows)
    return {'entries': entries, 'watching_count': movie_count + len(entries)}


def profile_entry(tracked, media, favorite, owner, episodes, movie_completed, season_ratings, today):
    entry = tracking_projection.entry_data(tracked, media, owner, favorite=bool(tracked.favorite or favorite))
    entry['availability_dot'], entry['availability_reason'] = False, None
    if media.media_type == MediaType.movie:
        entry['progress'] = int(bool(entry['progress'] or entry['status'] == 'completed' or movie_completed))
    else:
        if not owner:
            entry['has_season_ratings'] = bool(season_ratings or any(
                int(number) > 0 and score and score > 0 for number, score in (tracked.season_scores or {}).items()))
        project_series(entry, media, episodes, today, owner, latest_activity=tracked.latest_episode_activity)
    return entry


def watching_series_entry(tracked, media, favorite, episodes, today, *, library_available, library_desired):
    from core.tracking_editor import apply_editor_context

    entry = profile_entry(tracked, media, favorite, True, episodes, False, False, today)
    apply_editor_context(entry, media, tracked, favorite, available=library_available,
                         desired=library_desired, include_background=True)
    entry['entry'].update(progress=entry['progress'], season_position=entry.get('season_position'))
    return entry


def present_window_rows(entries, ids, placements, season_display, last_unwatched_season):
    projected = (row for entry in entries for row in
                 list_rows(entry, placements.get(entry['id']), season_display, last_unwatched_season.get(entry['id'])))
    by_id = {entry.get('list_id', entry['id']): {key: value for key, value in entry.items() if key in ROW_FIELDS}
             for entry in projected}
    return [by_id[identifier] for identifier in dict.fromkeys(ids) if identifier in by_id]


def project_series(entry, media, episodes, today, owner, *, latest_activity=None):
    data = media.tmdb_data or {}
    release = EpisodeRelease(media.tvdb_air_schedule, today=today)
    pointer = data.get('last_episode_to_air') or {}
    entry['latest_released_position'] = (
        f"S{pointer['season_number']}E{pointer['episode_number']}"
        if pointer.get('season_number') is not None and pointer.get('episode_number') is not None else None
    )
    upcoming = data.get('next_episode_to_air') or {}
    entry['next_episode_to_air'] = {key: upcoming.get(key) for key in ('season_number', 'episode_number', 'air_date')} if upcoming else None
    episode_dates = [(row.season_number, row.release_date, row.id, bool(row.imported)) for row in episodes]
    entry['currently_airing'], entry['next_release_date'] = season_releases.current_airing_details(
        {**data, 'status': data.get('status') or media.status}, episode_dates, release=release)
    next_air_at = release.air_at(entry['next_release_date'])
    entry['next_release_at'] = next_air_at.isoformat() if next_air_at else None
    released = sorted(released_episodes(episodes, release), key=lambda row: (row.season_number or 0, row.episode_number or 0))
    watched = {row.id for row in released if row.watched}
    entry['availability_dot'], entry['availability_reason'] = season_releases.availability_dot(
        data, episode_dates, watched, entry['status'], release=release)
    if not data.get('tracking_catalogue_refreshed_at'):
        return
    entry['released_episodes'] = len(released)
    if owner:
        entry['progress_positions'] = [f'S{row.season_number}E{row.episode_number}' for row in released]
        counts = defaultdict(lambda: [0, 0])
        for row in released:
            count = counts[row.season_number]
            count[0] += int(row.watched)
            count[1] += 1
        metadata = {item['season_number']: item for item in data.get('seasons') or []
                    if isinstance(item, dict) and (item.get('season_number') or 0) > 0}
        entry['editor_progress'] = []
        for number in sorted(counts.keys() | metadata.keys()):
            seen, available = counts[number]
            info = metadata.get(number, {})
            total = max(available, info.get('episode_count') or 0)
            entry['editor_progress'].append([number, seen, available, total, bool(total and seen >= total),
                                             info.get('air_date')])
    if released:
        last = released[-1]
        entry['latest_released_position'] = f'S{last.season_number}E{last.episode_number}'
    entry['progress'] = sum(row.watched for row in released)
    last_watched = next((row for row in reversed(released) if row.watched), None)
    entry['season_position'] = f'S{last_watched.season_number}E{last_watched.episode_number}' if last_watched else None
    entry.update(tracking_projection.release_annotations(released, watched, entry['status']))
    if owner and entry['status'] == 'watching':
        active_id = (latest_activity or {}).get('episode_id')
        active = next((row for row in released if row.id == active_id), None)
        active = active or last_watched or next(iter(released), None)
        if active:
            from core.media_images import tmdb_image_url
            number = active.season_number
            members = [row for row in released if row.season_number == number]
            season = next((item for item in data.get('seasons') or [] if isinstance(item, dict)
                           and item.get('season_number') == number), {})
            next_watch = next((row for row in released if row.season_number >= number and not row.watched), None)
            last = next((row for row in reversed(members) if row.watched), None)
            entry['progress_season'] = {
                'number': number, 'name': (season.get('name') or '').strip() or f'Season {number}',
                'poster': tmdb_image_url(season.get('poster_path')), 'watched': sum(row.watched for row in members),
                'released': len(members), 'position': f'S{number} E{last.episode_number if last else 0}',
                'next_watch_id': next_watch.id if next_watch else None,
            }


def next_season_episode(data, number, order):
    marker = data.get('next_episode_to_air')
    if order == 'tmdb:aired' and isinstance(marker, dict) and marker.get('season_number') == number:
        return marker
    return None


def visible_seasons(groups, metadata, watched_ids, scores, today, catalogue_complete, *, release=None,
                    media=None, order='tmdb:aired', manual_completions=None):
    from core.series_editor import season_progress_total

    release = release or EpisodeRelease(today=today)
    by_number = {number: (episodes, expected) for number, episodes, expected in groups}
    previous_completed = False
    seasons = []
    numbers = sorted(by_number.keys() | metadata.keys())
    for number in numbers:
        info = metadata.get(number, {})
        episodes, expected = by_number.get(number, ([], info.get('episode_count') or 0))
        released = [episode for episode in episodes if season_completion.is_released(episode, today, release=release)]
        watched = sum(episode.id in watched_ids for episode in released)
        total = max(expected, len(episodes))
        manual = str(number) in (manual_completions or {})
        completed = manual or bool(total and (expected or catalogue_complete) and watched == total)
        if watched or previous_completed or manual:
            progress_total = season_progress_total(media, order, number, episodes, expected,
                {episode.id for episode in released}, release, latest=number == numbers[-1]) if media else None
            dates = [day for episode in episodes if (day := season_completion.release_day(episode))]
            air_date = info.get('air_date') or (min(dates).isoformat() if dates else None)
            reason = season_releases.season_availability(air_date, (ep.release_date for ep in episodes),
                len(released), release, completed=completed,
                next_episode=next_season_episode(media.tmdb_data or {}, number, order) if media else None)
            seasons.append(dict(number=number, name=info.get('name'), poster=info.get('poster_path'),
                year=air_date[:4] if air_date else None,
                total=(total or None) if progress_total is None else progress_total, watched=watched,
                score=scores.get(number) or None, completed=completed,
                upcoming=reason == 'upcoming', availability_reason=reason))
        previous_completed = completed
    return seasons


async def series_seasons(db, media, user_id, aired_scores):
    order, groups, metadata = await season_completion.season_groups(db, media, user_id, include_placeholders=True)
    watched = await season_completion.watched_episode_ids(db, user_id,
        [episode.id for _, episodes, _ in groups for episode in episodes])
    scores = {int(number): score for number, score in (aired_scores or {}).items()} if order == 'tmdb:aired' else {}
    scores.update((await db.execute(select(Rating.season_number, Rating.rating).where(
        Rating.user_id == user_id, Rating.media_id == media.id, Rating.season_number.is_not(None),
        Rating.episode_order == (None if order == 'tmdb:aired' else order)))).all())
    release = EpisodeRelease(media.tvdb_air_schedule)
    manual = await db.scalar(select(TrackedEntry.manual_season_completions).where(
        TrackedEntry.user_id == user_id, TrackedEntry.media_id == media.id))
    return {'order': order, 'seasons': visible_seasons(groups, metadata, watched, scores, release.today,
        bool((media.tmdb_data or {}).get('tracking_catalogue_refreshed_at')), release=release,
        media=media, order=order, manual_completions=(manual or {}).get(order))}


@dataclass(slots=True)
class ListSeason:
    number: int
    name: str
    total: int
    watched: int = 0
    completed: bool = False
    poster: str | None = None
    year: str | None = None
    score: float | None = None
    order: str = 'tmdb:aired'


@dataclass(slots=True)
class SeriesPlacement:
    parent_status: str | None
    completed: list[ListSeason]
    active: list[tuple[ListSeason, str]]


# Leave room for the season number while keeping PostgreSQL integer media IDs
# within JavaScript's safe integer range.
SEASON_ROW_STRIDE = 1 << 21


def season_row_id(media_id, season_number):
    return -(media_id * SEASON_ROW_STRIDE + season_number)


def media_id_for_row(identifier):
    if identifier < 0:
        return -identifier // SEASON_ROW_STRIDE
    return identifier


def can_detach(entry):
    return bool(entry.season_list_statuses or (entry.status != 'completed' and (entry.progress or entry.status == 'watching')))


def list_season(number, info, *, total=0, watched=0, completed=False, score=None, order='tmdb:aired'):
    return ListSeason(number, (info.get('name') or '').strip() or f'Season {number}',
        max(total, info.get('episode_count') or 0), watched, completed, info.get('poster_path'),
        (info.get('air_date') or '')[:4] or None, score or None, order)


async def series_placements(db, user_id, candidates, *, history=None):
    if not candidates:
        return {}
    # Current reconciliation already knows the selected episode order and
    # coverage. Select counts and names, without transferring episode IDs.
    season = SeriesSeason
    ratings_order = case((season.episode_order == 'tmdb:aired', None), else_=season.episode_order)
    rows = (await db.execute(select(season.media_id, season.season_number, season.episode_order,
        season.metadata_payload, func.jsonb_array_length(season.episode_ids).label('size'),
        SeasonTracking.watched_episodes, SeasonTracking.completed, Rating.rating)
        .select_from(season).join(SeasonTracking, SeasonTracking.season_id == season.id)
        .outerjoin(Rating, and_(Rating.media_id == season.media_id, Rating.user_id == SeasonTracking.user_id,
            Rating.season_number == season.season_number, Rating.episode_order.is_not_distinct_from(ratings_order)))
        .where(season.media_id.in_([identifier for identifier, _, _, _ in candidates]),
            SeasonTracking.user_id == user_id, SeasonTracking.current.is_(True)))).all()
    summaries = {}
    for row in rows:
        summaries.setdefault(row.media_id, []).append(row)
    if history is None:
        history = await episode_history(db, user_id, [data for identifier, entry, data, _ in candidates
            if can_detach(entry) and entry.progress and identifier not in summaries])
    counts = {}
    for identifier, entry, data, schedule in candidates:
        if summaries.get(identifier) or not entry.progress:
            continue
        release = EpisodeRelease(schedule)
        by_season = counts[identifier] = {}
        for episode in history(data):
            total, watched = by_season.get(episode.season_number, (0, 0))
            released = release.is_released(episode.release_date, episode.imported)
            by_season[episode.season_number] = total + 1, watched + int(bool(episode.watched and released))
    return placements_from_facts(candidates, summaries, counts)


def placements_from_facts(candidates, summaries, counts):
    placements = {}
    for identifier, entry, data, _ in candidates:
        summary = summaries.get(identifier, [])
        legacy_completed = entry.status == 'completed' and not entry.season_list_statuses
        if legacy_completed and not summary:
            continue
        placement = place_series(entry, data, summary, counts.get(identifier, {}) if entry.progress else {})
        if not legacy_completed or placement.active:
            placements[identifier] = placement
    return placements


def place_series(entry, data, reconciled, counts):
    order = reconciled[0].episode_order if reconciled else 'tmdb:aired'
    scores = entry.season_scores or {}
    metadata = {info['season_number']: info for info in data.get('seasons') or []
                if isinstance(info, dict) and (info.get('season_number') or 0) > 0} if order == 'tmdb:aired' else {}
    seasons = {number: list_season(number, info, score=scores.get(str(number))) for number, info in metadata.items()}
    for row in reconciled:
        info = {**metadata.get(row.season_number, {}),
                **{key: value for key, value in (row.metadata_payload or {}).items() if value}}
        score = row.rating if row.rating is not None else scores.get(str(row.season_number)) if order == 'tmdb:aired' else None
        seasons[row.season_number] = list_season(row.season_number, info, total=row.size,
            watched=row.watched_episodes, completed=row.completed, score=score, order=order)
    if not reconciled:
        for number, (total, watched) in counts.items():
            info = metadata.get(number, {})
            expected = info.get('episode_count') or 0
            seasons[number] = list_season(number, info, total=total, watched=watched,
                completed=bool((expected or data.get('tracking_catalogue_refreshed_at')) and watched == max(total, expected)),
                score=scores.get(str(number)))
    ordered = sorted(seasons.values(), key=lambda season: season.number)
    completed = [season for season in ordered if season.completed]
    cursor = entry.season_cursor if isinstance(entry.season_cursor, dict) else {}
    selected = seasons.get(cursor.get('season_number')) if cursor.get('order') == order else None
    # A later playback/import can supersede a previously saved cursor.
    latest = next((season for season in reversed(ordered) if season.watched), None)
    if (not selected or cursor.get('progress_season') or selected.watched != cursor.get('episode_count')
            or latest and latest.number > selected.number):
        selected = latest or next(iter(ordered), None)
    statuses = (entry.season_list_statuses or {}).get(order, {})
    active = [(season, statuses[str(season.number)]) for season in ordered if str(season.number) in statuses]
    if entry.status == 'completed' and completed:
        # Legacy entries can stay Completed after a later season gains partial progress.
        # Recover only the unfinished tail, never gaps in the completed history.
        tail = [season for season in ordered if season.number > completed[-1].number]
        started = [season for season in tail if season.watched and season.watched < season.total]
        if started:
            active.extend((season, 'watching') for season in started if str(season.number) not in statuses)
            following = next((season for season in tail if season.number > started[-1].number), None)
            if following and not following.watched and str(following.number) not in statuses:
                active.append((following, 'planning'))
    if selected and not active and entry.status != 'completed':
        if selected.completed and entry.status in ('watching', 'planning'):
            selected = next((season for season in ordered if season.number > selected.number and not season.completed), None)
        if selected and not selected.completed and (entry.status == 'watching' or completed):
            active.append((selected, entry.status))
    elif selected and active and selected.watched and not selected.completed and str(selected.number) not in statuses:
        if entry.status != 'completed':
            active.append((selected, entry.status))
    return SeriesPlacement('completed' if completed else None if active else entry.status, completed, active)


async def read_displayed_season_members(db, candidates):
    """Load compact evidence only for the detached seasons being rendered."""
    if not candidates:
        return {}
    requested = values(column('media_id', Integer), column('number', Integer), column('order_key', String),
        name='requested_seasons').data([(media.id, season.number, season.order) for media, season in candidates])
    episode = aliased(Media)
    position = ShowEpisodePosition
    aired = requested.c.order_key == 'tmdb:aired'
    rows = (await db.execute(select(requested.c.media_id, requested.c.number, episode.id, episode.tmdb_id, episode.tvdb_id,
        episode.season_number, episode.episode_number, episode.release_date,
        episode.tmdb_data['tracking_import_released'].as_boolean().is_(True).label('imported_release'),
        season_completion.episode_placeholder(episode).label('placeholder'))
        .select_from(requested).join(Media, Media.id == requested.c.media_id)
        .join(Show, or_(Show.tmdb_id == Media.tmdb_id, Show.tvdb_id == Media.tvdb_id))
        .join(episode, and_(episode.show_id == Show.id, episode.media_type == MediaType.episode,
                            episode.season_number > 0))
        .outerjoin(position, and_(~aired, position.series_tmdb_id == Media.tmdb_id,
            position.order_key == requested.c.order_key, position.display_season == requested.c.number,
            position.tmdb_episode_id == episode.tmdb_id))
        .where(or_(and_(aired, episode.season_number == requested.c.number), position.id.is_not(None)))
        .order_by(episode.episode_number))).all()
    by_media = defaultdict(dict)
    for row in rows:
        by_media[row.media_id, row.number][row.id] = row
    return by_media


async def displayed_seasons(db, candidates, history):
    detailed = detailed_season_candidates(candidates)
    by_media = await read_displayed_season_members(db, detailed)
    return season_display_from_evidence(candidates, history, by_media)


def detailed_season_candidates(candidates):
    # Aired rows can reuse the batch's existing history. Alternate orders need
    # mapped membership. The progress-total heuristic also needs placeholders.
    return [(media, season) for media, season in candidates if season.order != 'tmdb:aired'
                or media.tvdb_air_schedule or (media.tmdb_id
                    and ((media.tmdb_data or {}).get('status') or media.status) == 'Returning Series')]

def season_display_from_evidence(candidates, history, by_media):
    from core.series_editor import season_progress_total

    detailed_keys = {(media.id, season.number) for media, season in detailed_season_candidates(candidates)}
    display = {}
    for media, season in candidates:
        data = media.tmdb_data or {}
        key = media.id, season.number
        metadata = {item['season_number']: item for item in data.get('seasons') or []
                    if isinstance(item, dict) and (item.get('season_number') or 0) > 0}
        release = EpisodeRelease(media.tvdb_air_schedule)
        info = metadata.get(season.number, {}) if season.order == 'tmdb:aired' else {}
        total = None
        if key in detailed_keys:
            members = season_completion.catalogue_members(data, by_media.get(key, {}).values())
            latest = max([ep.season_number for ep in members] + list(metadata), default=season.number)
            if season.order == 'tmdb:aired':
                members = [ep for ep in members if ep.season_number == season.number]
            released = {ep.id for ep in members if season_completion.is_released(ep, release.today, release=release)}
            expected = metadata.get(season.number, {}).get('episode_count') or 0
            total = season_progress_total(media, season.order, season.number, members, expected,
                                          released, release, latest=season.number == latest)
        else:
            members = [ep for ep in history(data) if ep.season_number == season.number]
            released = {ep.id for ep in released_episodes(members, release)}
        reason = season_releases.season_availability(info.get('air_date'),
            (ep.release_date for ep in members), len(released), release, completed=season.completed,
            next_episode=next_season_episode(data, season.number, season.order))
        display[key] = (season.total if total is None else total, reason, len(released), info.get('air_date'))
    return display


def list_rows(entry, placement, season_display, last_unwatched_season):
    if not placement:
        yield {**entry, 'completed_seasons_only': True} if entry['status'] == 'completed' and entry['type'] == 'series' else entry
        return
    if 'editor_progress' in entry:
        completed = {season.number for season in placement.completed}
        alternate = any(season.order != 'tmdb:aired' for season, _ in placement.active) or any(
            season.order != 'tmdb:aired' for season in placement.completed)
        entry = {**entry, 'editor_progress': [] if alternate else [
            [number, count, released, total, done or number in completed, date]
            for number, count, released, total, done, date in entry['editor_progress']]}
    if placement.parent_status:
        parent = {**entry, 'status': placement.parent_status,
                  'completed_seasons_only': placement.parent_status == 'completed'}
        if placement.completed:
            finished = placement.completed[-1]
            parent.update(progress=sum(item.watched for item in placement.completed),
                season_position=f'S{finished.number}E{finished.watched}')
        yield parent
    for season, status in placement.active:
        total, reason, released, date = season_display.get((entry['id'], season.number), (season.total, None, None, None))
        editor_progress = entry.get('editor_progress')
        if editor_progress is not None and released is not None:
            scoped = [season.number, season.watched, released, total, season.completed, date]
            editor_progress = sorted([row for row in editor_progress if row[0] != season.number] + [scoped])
        yield {**entry, 'list_id': season_row_id(entry['id'], season.number), 'status': status,
            **({'editor_progress': editor_progress} if editor_progress is not None else {}),
            'series_title': entry['title'], 'series_poster': entry['poster'],
            'title': f"{entry['title']} - {season.name}", 'poster': season.poster or entry['poster'],
            'year': season.year or entry['year'], 'progress': season.watched, 'score': season.score,
            'rewatch_count': 0 if placement.parent_status else entry['rewatch_count'],
            'notes': None if placement.parent_status else entry['notes'],
            'availability_dot': reason is not None, 'availability_reason': reason,
            'list_season': {'number': season.number, 'order': season.order,
                            'can_increment': last_unwatched_season >= season.number
                                if last_unwatched_season is not None and season.order == 'tmdb:aired' else None,
                            'total': total}}


@dataclass(slots=True)
class Member:
    id: int
    title: str
    status: str
    score: float | None
    progress: int
    updated: datetime
    year: str
    genres: list[str]
    favorite: bool
    rank: int

    def index_row(self):
        return (self.id, self.title, self.status, self.score, self.progress,
            self.updated.isoformat() if self.updated else None, self.year or None,
            self.genres, self.favorite, None, self.rank)


async def members(db, user_id, scope: ScreenScope, *, progress=False, cap=None, placements=None, show_anime=None,
                  anime_ids=None, canonical=None):
    if show_anime is None:
        show_anime = await anime_is_visible(db)
    inputs = await member_inputs(db, user_id, scope, progress=progress, cap=cap,
                                 include_anime=not show_anime or anime_ids is not None, canonical=canonical)
    if inputs is None:
        return None
    if anime_ids is not None:
        anime_ids.update(row.id for row, data in inputs if tracking_projection.is_anime_data(data))
    if canonical is not None:
        canonical.rows = canonical_rows(inputs, show_anime=show_anime)
    return await project_members(db, user_id, inputs, show_anime=show_anime, progress=progress,
                                 cap=cap, placements=placements)


class MemberInput(NamedTuple):
    id: int
    title: str
    media_type: MediaType
    release_date: str | None
    tvdb_air_schedule: dict | None
    status: str
    rating_mode: str
    manual_score: float | None
    season_scores: dict | None
    progress: int
    updated_at: datetime
    season_cursor: dict | None
    season_list_statuses: dict | None
    favorite: bool


def canonical_rows(inputs, *, show_anime):
    return [(row.id, row.media_type.value, row.status, effective_score(row.rating_mode, row.manual_score, row.season_scores))
            for row, data in inputs if show_anime or not tracking_projection.is_anime_data(data)]


async def member_inputs(db, user_id, scope: ScreenScope, *, progress, cap, include_anime, media_ids=None, canonical=None):
    metadata = Media.tmdb_data
    anime_keys = ('origin_country', 'production_countries', 'original_language') if include_anime else ()
    history_keys = ('tracking_episode_ids', 'tracking_import_episode_media_ids',
        'tracking_catalogue_provider', 'tracking_catalogue_refreshed_at') if scope != 'movie' else ()
    season_keys = ('seasons',) if scope != 'movie' else ()
    keys = ('genres', *anime_keys, *history_keys, *season_keys)
    detach_candidate = or_(TrackedEntry.season_list_statuses.is_not(None),
        and_(TrackedEntry.status != 'completed', or_(TrackedEntry.status == 'watching', TrackedEntry.progress > 0)))
    columns = (Media.id, func.lower(Media.title).label('title'), Media.media_type, Media.release_date, Media.tvdb_air_schedule,
        TrackedEntry.status, TrackedEntry.rating_mode, TrackedEntry.manual_score, TrackedEntry.season_scores,
        TrackedEntry.progress, TrackedEntry.updated_at, TrackedEntry.season_cursor, TrackedEntry.season_list_statuses,
        (TrackedEntry.favorite | MediaFavorite.media_id.is_not(None)).label('favorite'),
        *(metadata[key].label(key) for key in ('genres', *anime_keys)),
        *(case((detach_candidate, metadata[key]), else_=None).label(key) for key in season_keys),
        *((metadata[key] if progress else case((detach_candidate & (TrackedEntry.progress > 0), metadata[key]), else_=None))
            .label(key) for key in history_keys))
    query = membership(user_id, scope, columns).order_by(func.lower(Media.title), Media.id)
    if media_ids is not None:
        query = query.where(Media.id.in_(media_ids))
    if cap is not None:
        query = query.limit(cap + 1)
    if canonical is not None:
        # Preserve the revision for an empty list without a separate round trip.
        snapshot = select(screen_membership.revision(user_id).label('membership_revision')).subquery()
        inputs = query.lateral()
        result = (await db.execute(select(*inputs.c, snapshot.c.membership_revision)
            .select_from(snapshot.outerjoin(inputs, true())).order_by(inputs.c.title, inputs.c.id))).all()
        canonical.revision = result[0].membership_revision
        rows = [row for row in result if row.id is not None]
    else:
        rows = (await db.execute(query)).all()
    # A capped result is never represented as a complete local index.
    if cap is not None and len(rows) > cap:
        return None
    return [(row, {key: row._mapping[key] for key in keys if row._mapping[key] is not None}) for row in rows]


async def project_members(db, user_id, inputs, *, show_anime, progress, cap, placements, now=None):
    inputs = [(row, data) for row, data in inputs if show_anime or not tracking_projection.is_anime_data(data)]
    movies = [row.id for row, _ in inputs if row.media_type == MediaType.movie] if progress else []
    series, candidates = [], []
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date()
    for row, data in inputs:
        if row.media_type != MediaType.series:
            continue
        detach = can_detach(row)
        placement = detach or row.progress > 0
        released_progress = progress and bool(data.get('tracking_catalogue_refreshed_at'))
        if placement:
            candidates.append((row.id, row, data, row.tvdb_air_schedule))
        if placement or released_progress:
            release = EpisodeRelease(row.tvdb_air_schedule, today=today, now=now)
            series.append(screen_list_facts.series_request(row, data, release, placement=placement,
                legacy=bool(detach and row.progress), progress=released_progress))
    reconciled, counts, completed = await screen_list_facts.load(db, user_id, series, movies, today.isoformat())
    projected = placements_from_facts(candidates, reconciled, counts)
    if placements is not None:
        placements.update(projected)
    result = []
    for rank, (row, data) in enumerate(inputs):
        count = row.progress
        if row.media_type == MediaType.movie:
            count = int(bool(count or row.status == 'completed' or row.id in completed))
        elif progress and data.get('tracking_catalogue_refreshed_at'):
            count = sum(watched for _, watched in counts.get(row.id, {}).values())
        year = (row.release_date or '')[:4]
        year = year if len(year) == 4 and year.isascii() and year.isdigit() else ''
        genres = tracking_projection.media_genres(data)
        placement = projected.get(row.id)
        parent_status = placement.parent_status if placement else row.status
        if parent_status:
            if placement and placement.completed:
                count = sum(season.watched for season in placement.completed)
            result.append(Member(row.id, row.title, parent_status, effective_score(row.rating_mode, row.manual_score, row.season_scores),
                count, row.updated_at, year, genres, bool(row.favorite), rank))
        for season, status in placement.active if placement else ():
            result.append(Member(season_row_id(row.id, season.number), f'{row.title} - {season.name.lower()}', status, season.score, season.watched,
                row.updated_at, season.year or year, genres, bool(row.favorite), rank))
    if cap is not None and len(result) > cap:
        return None
    return result


def select_page(entries, *, status, sort, q, genre, year, favorites, offset, limit, status_order=STATUS_ORDER):
    status_counts, group_counts = {}, {}
    for member in entries:
        status_counts[member.status] = status_counts.get(member.status, 0) + 1
    needle = q.strip().lower()
    matches = [member for member in entries if (not status or member.status == status) and needle in member.title
        and (not genre or genre in member.genres) and (not year or year == member.year) and (not favorites or member.favorite)]
    def order(member):
        if sort == 'score':
            return member.score is None, -(member.score or 0), member.id
        if sort == 'progress':
            return -member.progress, member.id
        if sort == 'updated':
            return member.updated or datetime.min, -member.id
        return member.rank,
    matches.sort(key=order, reverse=sort == 'updated')
    matches.sort(key=lambda member: status_order.get(member.status, len(status_order)))
    for member in matches:
        group_counts[member.status] = group_counts.get(member.status, 0) + 1
    return [member.id for member in matches[offset:offset + limit]], dict(
        offset=offset, total=len(matches), status_counts=status_counts, group_counts=group_counts,
        genres=sorted({genre for member in entries for genre in member.genres}),
        years=sorted({member.year for member in entries if member.year}, reverse=True))
