"""One current, owner-authorized read for Home's progress and releases."""

from datetime import date

from sqlalchemy import Integer, String, and_, case, cast, func, literal, or_, select, true, union_all
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.orm import aliased, load_only

from core import game_tracking, screen_list, season_releases, tracking_projection
from dependencies import invalid_session
from models import GlobalSettings, Media, Show, User, UserProfileData, UserSettings, WatchEvent
from models.base import MediaType
from models.catalogue import CatalogueEntity
from models.games import GameAchievement, GameAchievementUnlock, GameEntry, GameFavorite
from models.tracking import MediaFavorite, TrackedEntry, TrackingPreferences


def _panels_query(claims, *, screen, games, today, sidebar=False):
    user_id, session_version = claims
    viewer = (select(User.id, func.coalesce(GlobalSettings.show_anime, False).label('show_anime'),
                     (User.is_admin | User.games_access).label('games_allowed'))
              .select_from(User).outerjoin(GlobalSettings, GlobalSettings.id == 1)
              .where(User.id == user_id, User.session_version == session_version))
    if sidebar:
        game_categories = UserSettings.preferences['list_categories']['game']
        viewer = (viewer.outerjoin(TrackingPreferences, TrackingPreferences.user_id == User.id)
                  .outerjoin(UserSettings, UserSettings.user_id == User.id)
                  .add_columns(User.username,
                      func.coalesce(TrackingPreferences.show_movies_series, True).label('show_screen'),
                      (func.coalesce(TrackingPreferences.show_games, True) &
                       ~func.coalesce(game_categories['hidden'].contains(['playing']), False)).label('show_playing'),
                      func.coalesce(TrackingPreferences.show_game_achievements, True).label('show_achievements'),
                      game_categories.label('game_categories')))
    viewer = viewer.cte('home_viewer')

    def tagged(kind, *, media_id=None, tracked_id=None, show_id=None, episode_id=None, game_entry_id=None, total=None):
        # A union preserves independent row sets without multiplying panel rows.
        return select(literal(kind).label('panel'), *(cast(None, Integer).label(name) if column is None else column.label(name)
            for name, column in (('media_id', media_id), ('tracked_id', tracked_id), ('show_id', show_id),
                                 ('episode_id', episode_id), ('game_entry_id', game_entry_id), ('total', total))))

    branches = [tagged('viewer')]
    if screen:
        tracked = (select(TrackedEntry.id, TrackedEntry.status, Media.id.label('media_id'), Media.media_type)
                   .select_from(viewer).join(TrackedEntry, TrackedEntry.user_id == viewer.c.id)
                   .join(Media, Media.id == TrackedEntry.media_id).where(or_(Media.media_type == MediaType.series,
                        and_(Media.media_type == MediaType.movie, TrackedEntry.status == 'watching')))
                   .where(viewer.c.show_screen if sidebar else true()).cte('home_tracked'))
        watching = (select(tracked.c.id, tracked.c.media_id).where(tracked.c.media_type == MediaType.series,
                    tracked.c.status == 'watching').cte('home_watching'))
        branches += [
            tagged('watching', media_id=watching.c.media_id, tracked_id=watching.c.id).select_from(watching),
            tagged('movie', media_id=tracked.c.media_id).select_from(tracked).where(tracked.c.media_type == MediaType.movie),
            tagged('upcoming', media_id=tracked.c.media_id, show_id=Show.id).select_from(tracked)
                .join(Media, Media.id == tracked.c.media_id).outerjoin(Show, or_(
                    Media.tmdb_id == Show.tmdb_id, Media.tvdb_id == Show.tvdb_id))
                .where(tracked.c.media_type == MediaType.series, or_(
                    _could_have_upcoming(Media.tmdb_data, today), _could_have_upcoming(Show.tmdb_data, today))),
            tagged('episode', episode_id=_watched_catalogue(watching).c.id),
        ]
    if games:
        playing = (select(GameEntry.id, func.count().over().label('total')).select_from(viewer)
                   .join(GameEntry, GameEntry.user_id == viewer.c.id)
                   .where(viewer.c.games_allowed, GameEntry.status == 'playing')
                   .where(viewer.c.show_playing if sidebar else true())
                   .order_by(GameEntry.updated_at.desc(), GameEntry.work_id).limit(12).subquery())
        branches.append(tagged('playing', game_entry_id=playing.c.id, total=playing.c.total))

    panels = union_all(*branches).subquery() if len(branches) > 1 else branches[0].subquery()
    watched_cte = (
        select(WatchEvent.media_id)
        .where(WatchEvent.user_id == user_id, WatchEvent.completed.is_(True))
        .distinct()
        .cte('home_watched')
    )
    imported_col = Media.tmdb_data['tracking_import_released'].as_boolean()
    episode = (
        select(
            Media.id,
            Media.tmdb_id,
            Media.tvdb_id,
            Media.season_number,
            Media.episode_number,
            Media.release_date,
            imported_col.label('imported'),
            (watched_cte.c.media_id.is_not(None)).label('watched'),
        )
        .select_from(Media)
        .outerjoin(watched_cte, watched_cte.c.media_id == Media.id)
        .where(
            Media.id == panels.c.episode_id,
            Media.media_type == MediaType.episode,
            Media.season_number > 0,
            or_(Media.release_date.is_not(None), imported_col.is_(True)),
        )
        .correlate(panels)
        .lateral()
    )
    item = aliased(Media)
    favorite = select(MediaFavorite.media_id).where(MediaFavorite.user_id == user_id,
                                                   MediaFavorite.media_id == Media.id).exists()
    pin = select(UserProfileData.game_banners[cast(GameEntry.work_id, String)].astext).where(
        UserProfileData.user_id == user_id).correlate(GameEntry).scalar_subquery()
    game_favorite = select(GameFavorite.work_id).where(GameFavorite.user_id == user_id,
                                                     GameFavorite.work_id == GameEntry.work_id).exists()
    exact = (select(func.count()).select_from(GameAchievementUnlock)
             .join(GameAchievement, GameAchievement.id == GameAchievementUnlock.achievement_id)
             .where(GameAchievement.active.is_(True), GameAchievementUnlock.user_id == user_id,
                    GameAchievementUnlock.work_id == GameEntry.work_id).correlate(GameEntry).scalar_subquery())
    # Movie rows only contribute an anime-aware count. Keep their media payload out of the result.
    anime_keys = ('genres', 'origin_country', 'production_countries', 'original_language')
    movie_anime = func.jsonb_build_object(*(value for key in anime_keys for value in (key, item.tmdb_data[key])))
    query = (select(panels.c.panel, viewer.c.show_anime, TrackedEntry, Media, Show, *episode.c,
                    movie_anime.label('movie_anime'), favorite.label('favorite'), GameEntry, CatalogueEntity,
                    panels.c.total, case((GameEntry.id.is_not(None), pin)).label('pin'), game_favorite.label('game_favorite'),
                    case((GameEntry.id.is_not(None), exact), else_=0).label('exact'))
             .select_from(viewer).join(panels, true()).outerjoin(TrackedEntry, TrackedEntry.id == panels.c.tracked_id)
             .outerjoin(Media, and_(Media.id == panels.c.media_id, panels.c.panel != 'movie'))
             .outerjoin(item, and_(item.id == panels.c.media_id, panels.c.panel == 'movie', ~viewer.c.show_anime))
             .outerjoin(Show, Show.id == panels.c.show_id).outerjoin(episode, true())
             .outerjoin(GameEntry, GameEntry.id == panels.c.game_entry_id)
             .outerjoin(CatalogueEntity, and_(CatalogueEntity.id == GameEntry.work_id, CatalogueEntity.kind == 'game'))
             .options(load_only(Show.canonical_source, Show.tmdb_data, raiseload=True))
             .order_by(Media.title, Media.id, GameEntry.updated_at.desc(), GameEntry.work_id))
    if sidebar:
        query = query.add_columns(*(case((panels.c.panel == 'viewer', column)).label(column.key)
                                    for column in (viewer.c.username, viewer.c.show_screen, viewer.c.show_playing,
                                                   viewer.c.games_allowed, viewer.c.show_achievements, viewer.c.game_categories)))
    return screen_list.window_card_overlays(query, user_id, 'series', True, library_rows=panels.c.panel == 'watching')


def _could_have_upcoming(data, today):
    # Compare canonical date prefixes in SQL. Let the canonical projector parse
    # alternate ISO formats and choose which provider and season take precedence.
    candidate = cast('''$.seasons[*] ? (@.season_number.type() == "number" && @.season_number > 1 &&
        @.air_date.type() == "string" && (@.air_date >= $today ||
        !(@.air_date like_regex "^[0-9]{4}-[0-9]{2}-[0-9]{2}")))''', JSONPATH)
    return func.jsonb_path_exists(data, candidate, func.jsonb_build_object('today', today.isoformat()))


def _watched_catalogue(watching):
    """Use the same native and imported episode identities as the owner list."""
    data = Media.tmdb_data
    episode = aliased(Media)

    def ids(key, column, predicate):
        # Absent and JSON null metadata represent an empty identity list.
        values = func.jsonb_array_elements_text(case((func.jsonb_typeof(data[key]) == 'array', data[key]),
                                                    else_=None)).table_valued('value').lateral()
        return (select(episode.id).select_from(watching).join(Media, Media.id == watching.c.media_id)
                .join(values, true()).join(episode, column == cast(values.c.value, Integer))
                .where(episode.media_type == MediaType.episode, predicate))

    tvdb = data['tracking_catalogue_provider'].astext.is_not_distinct_from('tvdb')
    candidates = ids('tracking_episode_ids', episode.tmdb_id, ~tvdb).union(
        ids('tracking_episode_ids', episode.tvdb_id, tvdb),
        ids('tracking_import_episode_media_ids', episode.id, true()),
    )
    return candidates.subquery()


async def read(db, claims, *, screen, games, today=None, sidebar=False):
    today = today or date.today()
    rows = (await db.execute(_panels_query(claims, screen=screen, games=games, today=today, sidebar=sidebar))).all()
    if not rows:
        raise invalid_session()
    show_anime = rows[0].show_anime
    history = screen_list.episode_history_index(row for row in rows if row.panel == 'episode' and row.id is not None)
    entries, upcoming, playing = [], [], []
    movie_count = game_total = 0
    for row in rows:
        if row.panel == 'movie':
            movie_count += show_anime or not tracking_projection.is_anime_data(row.movie_anime)
        elif row.panel == 'playing':
            game_total = row.total
            if row.CatalogueEntity is not None:
                playing.append(game_tracking.present(row.CatalogueEntity, row.GameEntry, favorite=row.game_favorite,
                                                     exact_count=row.exact, pinned_banner=row.pin))
        elif row.panel in ('watching', 'upcoming') and (show_anime or not tracking_projection.is_anime(row.Media)):
            if row.panel == 'watching':
                entries.append(screen_list.watching_series_entry(row.TrackedEntry, row.Media, row.favorite,
                    history(row.Media.tmdb_data or {}), today,
                    library_available=row.library_available, library_desired=row.library_desired))
            elif (card := season_releases.upcoming_season_card(row.Media, row.Show, today)) is not None:
                upcoming.append(card)
    result = {'progress': {'entries': entries, 'watching_count': movie_count + len(entries)},
              'upcoming': {'results': upcoming}, 'playing': {'results': playing, 'total': game_total}}
    if sidebar:
        from core.list_categories import resolve
        viewer = next(row for row in rows if row.panel == 'viewer')
        presentation = resolve(preferences={'list_categories': {'game': viewer.game_categories}})
        result['sidebar'] = {'viewer_id': claims[0], 'username': viewer.username, 'show_screen': viewer.show_screen,
                             'show_playing': viewer.games_allowed and viewer.show_playing,
                             'show_achievements': viewer.show_achievements,
                             'playing_label': next(category.label for category in presentation.categories
                                                   if category.id == 'playing')}
    return result
