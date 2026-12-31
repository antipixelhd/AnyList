# ruff: noqa
from ._shared import *

async def profile_list(username: str, media_type: Literal["movie", "series", "all"], db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    user, owner = await profile_access(db, username, viewer)
    from core.screen_list import rows_for_profile
    entries = await rows_for_profile(db, user.id, viewer, owner, media_type)
    following = False
    follows_you = False
    if viewer and not owner:
        following = (await db.execute(select(Follow.id).where(Follow.follower_id == viewer.id, Follow.following_id == user.id))).scalar_one_or_none() is not None
        follows_you = (await db.execute(select(Follow.id).where(Follow.follower_id == user.id, Follow.following_id == viewer.id))).scalar_one_or_none() is not None
    prefs=await db.get(TrackingPreferences,user.id)
    return {
        "profile": {"id": user.id, "username": user.username, "display_name": user.display_name,
                    "bio": user.profile.bio if user.profile else None, "profile_color": user.profile.profile_color if user.profile else "#3db4f2",
                    "has_avatar": bool(user.profile and user.profile.avatar_path)},
        "owner": owner, "following": following, "follows_you": follows_you,
        "combine_lists":True if prefs is None else prefs.combine_lists,
        "entries": entries,
    }

async def home_panels(db: ScreenListDB, token: Annotated[str, Depends(oauth2_scheme)], response: Response,
                      screen: bool = True, games: bool = True, sidebar: bool = False) -> dict:
    from core import home_panels as panels

    response.headers['Cache-Control'] = 'private, no-store'
    return await panels.read(db, strict_session_claims(token), screen=screen, games=games, sidebar=sidebar)

async def home_progress(db: ScreenListDB, viewer: Annotated[User, Depends(get_current_user)], response: Response) -> dict:
    from core import screen_list

    response.headers['Cache-Control'] = 'private, no-store'
    return await screen_list.home_progress(db, viewer)

async def home_activity(db: ScreenListDB, token: Annotated[str, Depends(oauth2_scheme)], response: Response,
                        screen: bool = True, games: bool = True) -> dict:
    from core import activity_feed, game_activity
    from core.game_access import allowed

    response.headers['Cache-Control'] = 'private, no-store'
    viewer_id, version = strict_session_claims(token)
    cards, (screen, games) = await activity_feed.read(
        db, viewer_id=viewer_id, version=version, screen=screen, games=games, home=True)
    if cards is not None:
        return {'results': activity_feed.home_cards(cards), 'unavailable': []}
    viewer = await get_current_user(db=db, token=token)
    reads = {}
    if screen:
        reads['screen'] = lambda: activity(db, viewer)
    if games and allowed(viewer):
        async def game_results():
            return {'results': await game_activity.rows(db, game_activity.following_ids(viewer.id), public_only=True)}
        reads['game'] = game_results
    cards = {}
    unavailable = []
    for domain, load in reads.items():
        try:
            async with db.begin_nested():
                payload = await load()
        except Exception as error:
            logging.getLogger(__name__).warning('Home %s activity unavailable (%s)', domain, type(error).__name__)
            unavailable.append(domain)
            continue
        for card in payload['results']:
            previous = cards.get(card['key'])
            if previous is None or card['created_at'] > previous['created_at']:
                cards[card['key']] = card
    if reads and len(unavailable) == len(reads):
        raise HTTPException(503, 'Activity is temporarily unavailable.')
    ordered = sorted(cards.values(), key=lambda card: (card['created_at'], card['key']), reverse=True)
    return {'results': activity_feed.home_cards(ordered[:60]), 'unavailable': unavailable}

async def profile_list_page(username: str, media_type: ScreenListScope, db: ScreenListDB,
        viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks, status: TrackingStatus | None = None,
        sort: Literal['title', 'score', 'progress', 'updated'] = 'title',
        q: Annotated[str, Query(max_length=200)] = '', genre: Annotated[str, Query(max_length=200)] = '',
        year: Annotated[str | None, Query(pattern=r'^\d{4}$')] = None, favorites: bool = False,
        offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 100,
        include_local_filters: bool = False, include_resident_list: bool = False):
    from core import list_categories, profile_list_read_model, screen_list
    from core.tracking_access import screen_window_context
    if media_type == 'movie':
        from core import movie_profile_window
        response.headers['Cache-Control'] = 'private, no-store'
        return await movie_profile_window.window(db, username, viewer, status=status, sort=sort, q=q, genre=genre,
                                               year=year, favorites=favorites, offset=offset, limit=limit,
                                               include_local_filters=include_local_filters,
                                               include_resident_list=include_resident_list)
    response.headers['Cache-Control'] = 'private, no-store'
    filters = dict(status=status, sort=sort, q=q, genre=genre, year=year, favorites=favorites, offset=offset, limit=limit)
    prepared = None
    active = False
    if media_type != 'movie':
        from core import indexed_profile_placements
        header, presentation, show_anime, active, prepared = await indexed_profile_placements.select_page(
            db, username, viewer, media_type, include_resident_list=include_resident_list, **filters)
        if active and prepared is None:
            background_tasks.add_task(indexed_profile_placements.refresh_requested_owner, db.bind, header['id'])
    else:
        header, preferences, show_anime = await screen_window_context(db, username, viewer)
        presentation = list_categories.resolve('screen', preferences=preferences)
    user_id, owner = header['id'], header['owner']
    if prepared is not None:
        return {**prepared, 'profile': header, 'category_presentation': presentation}
    placements = {}
    show_anime, members = await profile_list_read_model.screen_members(db, background_tasks, user_id, media_type,
        progress=sort == 'progress', placements=placements, show_anime=show_anime, schedule_build=not active)
    if members is None:
        members = await screen_list.members(db, user_id, media_type, progress=sort == 'progress', placements=placements,
            show_anime=show_anime)
    status_order = {category.id: index for index, category in enumerate(presentation.categories)}
    ids, page = screen_list.select_page(members, status_order=status_order, **filters)
    results = await screen_list.rows_for_profile(db, user_id, viewer, owner, media_type, ids, placements=placements,
        show_anime=show_anime)
    return {**page, 'results': results, 'profile': header,
        'category_presentation': presentation}

async def profile_list_compare(username: str, media_type: ScreenListScope, db: ScreenListDB,
        viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks,
        show_all: bool = False, sort: Literal['target', 'viewer'] = 'target',
        status: str | None = None, q: str = '', genre: str = '', year: str | None = None,
        favorites: bool = False):
    """Keep target statuses for overlaps and use viewer statuses for viewer-only titles."""
    from collections import Counter
    from core import list_categories, profile_list_read_model, screen_list
    from core.tracking_access import anime_is_visible, profile_header, profile_access
    from models.profile import UserProfileData

    response.headers['Cache-Control'] = 'private, no-store'
    if viewer is None:
        raise HTTPException(status_code=401, detail='Sign in to compare profiles')
    target, target_owner = await profile_access(db, username, viewer)
    if target_owner:
        raise HTTPException(400, 'A profile cannot be compared with itself')
    show_anime = await anime_is_visible(db)
    target_placements: dict = {}
    _, target_members = await profile_list_read_model.screen_members(
        db, background_tasks, target.id, media_type, progress=False,
        placements=target_placements, show_anime=show_anime, schedule_build=False,
    )
    if target_members is None:
        target_members = await screen_list.members(
            db, target.id, media_type, progress=False, placements=target_placements, show_anime=show_anime
        ) or []
    viewer_placements: dict = {}
    _, viewer_members = await profile_list_read_model.screen_members(
        db, background_tasks, viewer.id, media_type, progress=False, placements=viewer_placements,
        show_anime=show_anime, schedule_build=False,
    )
    if viewer_members is None:
        viewer_members = await screen_list.members(
            db, viewer.id, media_type, progress=False, placements=viewer_placements, show_anime=show_anime
        ) or []

    viewer_scores = {m.id: m.score for m in viewer_members if m.score is not None}
    viewer_favorites = {m.id for m in viewer_members if m.favorite is True}
    search = q.strip().casefold()

    target_ids = {m.id for m in target_members}
    candidates = list(target_members)
    if show_all:
        candidates.extend(m for m in viewer_members if m.id not in target_ids)

    def matches(member):
        return (
            (not search or search in member.title)
            and (not genre or genre in member.genres)
            and (not year or member.year == year)
            and (not favorites or member.favorite is True)
            and (show_all or (member.score is not None and viewer_scores.get(member.id) is not None))
        )

    eligible = [m for m in candidates if matches(m)]
    status_counts = dict(Counter(m.status for m in eligible))
    filtered = [m for m in eligible if not status or m.status == status]
    group_counts = dict(Counter(m.status for m in filtered))
    presentation = await list_categories.read(db, target.id, domain='screen')
    status_order = {category.id: index for index, category in enumerate(presentation.categories)}

    if not filtered:
        profile = await profile_header(db, target, False, viewer)
        viewer_profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == viewer.id))
        return {
            'results': [], 'total': 0, 'profile': profile,
            'viewer_profile_color': viewer_profile.profile_color if viewer_profile else '#3db4f2',
            'group_counts': group_counts, 'status_counts': status_counts,
        }

    hydrated = {}
    for user_id, placements, ids in (
        (target.id, target_placements, [m.id for m in filtered if m.id in target_ids]),
        (viewer.id, viewer_placements, [m.id for m in filtered if m.id not in target_ids]),
    ):
        if ids:
            for row in await screen_list.rows_for_profile(
                db, user_id, viewer, False, media_type, ids, placements=placements, show_anime=show_anime,
            ):
                hydrated[row.get('list_id', row.get('id'))] = row

    def compact(row, member):
        return {
            'id': row.get('id'), 'list_id': row.get('list_id', row.get('id')),
            'title': row.get('title', ''),
            'series_title': row.get('series_title'), 'type': row.get('type'),
            'status': member.status, 'score': member.score if member.id in target_ids else None, 'year': row.get('year'),
            'poster': row.get('poster'), 'progress': row.get('progress'),
            'updated_at': row.get('updated_at'), 'genres': row.get('genres', []),
            'favorite': member.id in target_ids and bool(row.get('favorite')), 'compare_favorite': member.id in viewer_favorites,
            'list_season': row.get('list_season'),
            'compare_score': viewer_scores.get(member.id),
        }

    rows = [
        compact(hydrated[member.id], member)
        for member in filtered
        if member.id in hydrated
    ]
    score = (lambda row: row['score'] if sort == 'target' else row['compare_score'])
    rows.sort(key=lambda row: (
        status_order.get(row['status'], len(status_order)),
        score(row) is None,
        -(score(row) or 0),
        str(row.get('title') or '').lower(),
        row['list_id'],
    ))

    profile = await profile_header(db, target, False, viewer)
    viewer_profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == viewer.id))
    return {
        'results': rows, 'total': len(rows), 'profile': profile,
        'viewer_profile_color': viewer_profile.profile_color if viewer_profile else '#3db4f2',
        'group_counts': group_counts, 'status_counts': status_counts,
    }

async def profile_list_index(username: str, media_type: ScreenListScope, db: ScreenListDB,
        viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks):
    from core import list_categories, profile_list_read_model, screen_membership
    from core.screen_list import members
    user, owner = await profile_access(db, username, viewer)
    canonical = screen_membership.Snapshot(media_type) if owner else None
    response.headers['Cache-Control'] = 'private, no-store'
    show_anime, result = await profile_list_read_model.screen_members(db, background_tasks, user.id, media_type,
        progress=True, cap=10000, canonical=canonical)
    if result is None:
        result = await members(db, user.id, media_type, progress=True, cap=10000, show_anime=show_anime, canonical=canonical)
    return {'complete': result is not None, 'results': [row.index_row() for row in result or []],
        **({'canonical_membership': canonical.payload(show_anime)} if canonical is not None and result is not None else {}),
        'category_presentation': await list_categories.read(db, user.id, domain='screen')}

async def profile_list_rows(username: str, media_type: ScreenListScope, db: ScreenListDB,
        viewer: ScreenListViewer, response: Response,
        ids: Annotated[list[Annotated[int, Field(ge=-(1 << 52) + 1, le=2147483647)]], Query(min_length=1, max_length=100)]):
    from core.screen_list import rows_for_profile
    if 0 in ids:
        raise HTTPException(422, 'List row IDs cannot be zero')
    user, owner = await profile_access(db, username, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    return await rows_for_profile(db, user.id, viewer, owner, media_type, ids)

async def profile_series_seasons(username: str, media_id: Annotated[int, Path(gt=0, le=2147483647)],
        db: ScreenListDB, viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], response: Response):
    from core import screen_list, tracking_episode_loading

    user, owner = await profile_access(db, username, viewer)
    user_id = user.id
    response.headers['Cache-Control'] = 'private, no-store'
    row = (await db.execute(select(Media, TrackedEntry.season_scores).join(TrackedEntry,
        TrackedEntry.media_id == Media.id).where(Media.id == media_id, Media.media_type == MediaType.series,
        TrackedEntry.user_id == user_id))).one_or_none()
    if row is None or (tracking_projection.is_anime(row[0]) and not await anime_is_visible(db)):
        raise HTTPException(404, 'Tracked series not found')
    media, scores = row
    status = {}
    if owner and (media.tmdb_id or media.tvdb_id) and not tracking_episode_loading.fresh(media):
        status = await tracking_episode_loading.ensure(db, media, user_id, wait_timeout=.25)
        if status.get('ready') and not status.get('pending'):
            await db.refresh(media)
    summary = await screen_list.series_seasons(db, media, user_id, scores)
    return {**summary, 'pending': status.get('pending', False) and not status.get('error'),
            'retry_after': status.get('retry_after'), 'unavailable': bool(status.get('error') and not summary['seasons'])}

async def refresh_my_statistics(
    response: Response,
    viewer: Annotated[User, Depends(get_current_user)],
) -> StatisticsRefresh:
    from core.statistics_refresh import refresh_account

    response.headers["Cache-Control"] = "private, no-store"
    return await refresh_account(viewer.id)

async def my_statistics_refresh_status(
    response: Response,
    viewer: Annotated[User, Depends(get_current_user)],
) -> StatisticsRefresh:
    from core.statistics_refresh import refresh_status

    response.headers["Cache-Control"] = "private, no-store"
    return await refresh_status(viewer.id)

async def profile_stats_overview(
    username: str,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    media_type: Annotated[MediaScope, Query()] = "all",
    section: Annotated[ScreenStatsSection | None, Query()] = None,
) -> dict:
    from core.statistics_snapshots import read_overview

    response.headers["Cache-Control"] = "private, no-store"
    return await read_overview(db, username, viewer, media_type, section=section)

async def people_overview(
    username: str,
    response: Response,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    show_screen: bool = True,
    show_games: bool = True,
) -> dict:
    from core import profile_overview

    response.headers['Cache-Control'] = 'private, no-store'
    return await profile_overview.read(db, background, username, viewer, show_screen, show_games)

async def profile_overview_summary(
    username: str,
    response: Response,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
) -> dict:
    from core import profile_overview_summary as summary

    response.headers['Cache-Control'] = 'private, no-store'
    return await summary.read(db, background, username, viewer)

async def profile_stats(username: str, media_type: Literal["movie", "series", "all"] = "all",
                        year: int | None = Query(None, ge=1900, le=2200), db: AsyncSession = Depends(get_db, scope="function"),
                        viewer: User | None = Depends(get_optional_user_or_api_key)):
    """Current list totals plus documented viewing statistics for a profile."""
    user, owner = await profile_access(db, username, viewer)
    following = False
    follows_you = False
    if viewer and not owner:
        following = (await db.execute(select(Follow.id).where(Follow.follower_id == viewer.id, Follow.following_id == user.id))).scalar_one_or_none() is not None
        follows_you = (await db.execute(select(Follow.id).where(Follow.follower_id == user.id, Follow.following_id == viewer.id))).scalar_one_or_none() is not None
    query = select(TrackedEntry, Media).join(Media, Media.id == TrackedEntry.media_id).where(
        TrackedEntry.user_id == user.id, Media.media_type.in_([MediaType.movie, MediaType.series]))
    if media_type != "all": query = query.where(Media.media_type == MediaType(media_type))
    entries = (await db.execute(query)).all()
    if not await anime_is_visible(db): entries = [row for row in entries if not tracking_projection.is_anime(row[1])]
    planning = [media for entry, media in entries if entry.status == "planning"]
    excluded_movies = {media.id for media in planning if media.media_type == MediaType.movie}
    excluded_shows = set()
    if planning:
        excluded_shows = set((await db.scalars(select(Show.id).where(or_(
            Show.tmdb_id.in_([media.tmdb_id for media in planning if media.media_type == MediaType.series and media.tmdb_id]),
            Show.tvdb_id.in_([media.tvdb_id for media in planning if media.media_type == MediaType.series and media.tvdb_id]),
        )))).all())
    entries = [(entry, media) for entry, media in entries if entry.status != "planning"]
    statuses = {status.value: 0 for status in TrackingStatus}
    scores, genres = [], {}
    for entry, media in entries:
        statuses[entry.status] = statuses.get(entry.status, 0) + 1
        score = effective_score(entry.rating_mode, entry.manual_score, entry.season_scores)
        if score: scores.append(float(score))
        for genre in tracking_projection.media_data(media)["genres"]: genres[genre] = genres.get(genre, 0) + 1

    # Keep the large event table in PostgreSQL. The previous implementation
    # materialized every completed event and joined Media objects into Python,
    # which made profile stats grow linearly in both heap and response time.
    event_filters = [
        WatchEvent.user_id == user.id,
        WatchEvent.completed.is_(True),
        Media.media_type.in_([MediaType.movie, MediaType.episode]),
    ]
    if excluded_movies:
        event_filters.append(~((Media.media_type == MediaType.movie) & Media.id.in_(excluded_movies)))
    if excluded_shows:
        event_filters.append(~((Media.media_type == MediaType.episode) & Media.show_id.in_(excluded_shows)))
    if media_type == "movie": event_filters.append(Media.media_type == MediaType.movie)
    elif media_type == "series": event_filters.append(Media.media_type == MediaType.episode)
    if year is not None:
        event_filters.extend((WatchEvent.watched_at.is_not(None), func.extract('year', WatchEvent.watched_at) == year))
    play_count = func.greatest(func.coalesce(WatchEvent.play_count, 1), 1)
    aggregate = (await db.execute(select(
        func.count(func.distinct(case((Media.media_type == MediaType.movie, Media.id)))).label('movies'),
        func.count(func.distinct(case((Media.media_type == MediaType.episode, Media.id)))).label('episodes'),
        func.count(func.distinct(case((Media.media_type == MediaType.episode, Media.show_id)))).label('shows'),
        func.count(func.distinct(case(((Media.media_type == MediaType.episode) & Media.show_id.is_not(None) & (Media.season_number > 0),
            func.concat(Media.show_id, ':', func.coalesce(Media.season_number, 0)))))).label('seasons'),
        func.coalesce(func.sum(play_count), 0).label('plays'),
        func.coalesce(func.sum(case((WatchEvent.watched_at.is_not(None),
            func.coalesce(Media.runtime, 0) * play_count), else_=0)), 0).label('minutes'),
    ).select_from(WatchEvent).join(Media, Media.id == WatchEvent.media_id).where(*event_filters))).one()
    month_expression = func.to_char(WatchEvent.watched_at, 'YYYY-MM')
    activity_query = select(
        month_expression.label('month'),
        func.coalesce(func.sum(case((Media.media_type == MediaType.movie, play_count), else_=0)), 0).label('movies'),
        func.coalesce(func.sum(case((Media.media_type == MediaType.episode, play_count), else_=0)), 0).label('episodes'),
    ).select_from(WatchEvent).join(Media, Media.id == WatchEvent.media_id).where(
        *event_filters, WatchEvent.watched_at.is_not(None)
    ).group_by(month_expression).order_by(month_expression)
    activity_rows = (await db.execute(activity_query)).all()
    movies = int(aggregate.movies or 0)
    episodes = int(aggregate.episodes or 0)
    shows = int(aggregate.shows or 0)
    seasons = int(aggregate.seasons or 0)
    documented_plays = int(aggregate.plays or 0)
    estimated_minutes = int(aggregate.minutes or 0)
    activity = {row.month: {'movies': int(row.movies or 0), 'episodes': int(row.episodes or 0)} for row in activity_rows}
    distribution = {step / 10: 0 for step in range(1, 101)}
    for score in scores: distribution[round(score, 1)] = distribution.get(round(score, 1), 0) + 1
    prefs = await db.get(TrackingPreferences, user.id)
    return {"profile":{"id":user.id,"username":user.username,"display_name":user.display_name,
                       "bio":user.profile.bio if user.profile else None,"profile_color":user.profile.profile_color if user.profile else "#3db4f2",
                       "has_avatar":bool(user.profile and user.profile.avatar_path),
                       "background_url":await profile_background_url(db,user.profile)},
            "owner":owner,"following":following,"follows_you":follows_you,
            "combine_lists":True if prefs is None else prefs.combine_lists,"media_type":media_type,"year":year,
            "current":{"total":len(entries),"statuses":statuses},
            "viewing":{"unique_titles":movies+shows,"unique_movies":movies,"unique_episodes":episodes,
                       "unique_seasons":seasons,"repeat_views":max(0,documented_plays-movies-episodes),
                       "estimated_watch_minutes":estimated_minutes},
            "scores":{"average":round(sum(scores)/len(scores),1) if scores else None,"rated":len(scores),
                      "distribution":[{"score":score,"count":count} for score,count in distribution.items()]},
            "genres":[{"genre":genre,"count":count} for genre,count in sorted(genres.items(),key=lambda item:(-item[1],item[0]))],
            "activity":[{"month":month,**counts} for month,counts in sorted(activity.items())]}
