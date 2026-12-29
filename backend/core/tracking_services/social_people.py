# ruff: noqa
from ._shared import *

async def person_social(
    username: str,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    response: Response,
) -> dict:
    from core import profile_social

    response.headers['Cache-Control'] = 'private, no-store'
    return await profile_social.read(db, background, username, viewer)

async def people_favorites(
    username: str,
    response: Response,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    show_screen: bool = True,
    show_games: bool = True,
    game_offset: Annotated[int, Query(ge=0)] = 0,
):
    from core.profile_favorites import read_prepared

    response.headers['Cache-Control'] = 'private, no-store'
    return await read_prepared(db, background, username, viewer, show_screen, show_games, game_offset)

async def person(username: str, background: BackgroundTasks, db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core import profile_social
    from core.activity_ratings import attach_series_ratings

    profile = await profile_social.read(db, background, username, viewer, counts=True)
    user_id = profile['id']
    show_anime = await anime_is_visible(db)
    entries = (await db.execute(select(TrackedEntry, Media).join(Media, Media.id == TrackedEntry.media_id).where(TrackedEntry.user_id == user_id))).all()
    if not show_anime:
        entries = [row for row in entries if not tracking_projection.is_anime(row[1])]
    scores = [score for entry, _ in entries if (score := effective_score(entry.rating_mode, entry.manual_score, entry.season_scores)) is not None]
    activity_rows = (await db.execute(select(TrackingActivity, Media).join(Media, Media.id == TrackingActivity.media_id)
        .where(TrackingActivity.user_id == user_id).order_by(TrackingActivity.created_at.desc()).limit(60))).all()
    if not show_anime:
        activity_rows = [row for row in activity_rows if not tracking_projection.is_anime(row[1])]
    prefs = await db.get(TrackingPreferences, user_id)
    favorite_media = {m.id: m for e, m in entries if e.favorite}
    for m in await db.scalars(select(Media).join(MediaFavorite, MediaFavorite.media_id == Media.id).where(MediaFavorite.user_id == user_id)):
        if show_anime or not tracking_projection.is_anime(m):
            favorite_media[m.id] = m
    favorite_order = list((prefs.favorite_order if prefs else None) or [])
    order_index = {media_id: index for index, media_id in enumerate(favorite_order)}
    favorites = sorted(favorite_media.values(), key=lambda m: (order_index.get(m.id, len(order_index)), m.id))
    recent_activity = tracking_projection.activity_data(activity_rows, limit=12)
    await attach_series_ratings(db, recent_activity, entries=(entry for entry, _ in entries), owner_id=user_id)
    return {**profile,
        "counts":{**profile['counts'], "movies":sum(m.media_type==MediaType.movie for e,m in entries),
                  "series":sum(m.media_type==MediaType.series for e,m in entries),
                  "completed":sum(e.status=='completed' for e,m in entries),"favorites":len(favorites),"rated":len(scores)},
        "average_score":round(sum(scores)/len(scores),1) if scores else None,
        "favorites":[tracking_projection.media_data(m) for m in favorites],
        "recent_activity":recent_activity}

async def reorder_favorites(body: FavoriteOrderBody, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    favorite_rows = (await db.execute(select(TrackedEntry.media_id, Media).join(
        Media, Media.id == TrackedEntry.media_id
    ).where(TrackedEntry.user_id == viewer.id, TrackedEntry.favorite.is_(True)))).all()
    favorites = {media_id: media for media_id, media in favorite_rows}
    for media in await db.scalars(select(Media).join(MediaFavorite, MediaFavorite.media_id == Media.id).where(MediaFavorite.user_id == viewer.id)):
        favorites[media.id] = media
    favorite_rows = list(favorites.items())
    show_anime = await anime_is_visible(db)
    visible_ids = {media_id for media_id, media in favorite_rows if show_anime or not tracking_projection.is_anime(media)}
    hidden_ids = {media_id for media_id, media in favorite_rows if not show_anime and tracking_projection.is_anime(media)}
    requested_ids = set(body.media_ids)
    if requested_ids != visible_ids:
        raise HTTPException(409, 'Favorite order must include every visible favorite exactly once')
    prefs = await db.get(TrackingPreferences, viewer.id)
    if prefs is None:
        prefs = TrackingPreferences(user_id=viewer.id)
        db.add(prefs)
    existing_hidden = [media_id for media_id in (prefs.favorite_order or []) if media_id in hidden_ids]
    new_hidden = [media_id for media_id, _ in favorite_rows if media_id in hidden_ids and media_id not in existing_hidden]
    prefs.favorite_order = [*body.media_ids, *existing_hidden, *new_hidden]
    await db.commit()
    return {"media_ids": body.media_ids}

async def quick_search_local(db: CategoryDB, viewer: CategoryViewer, response: Response,
                             q: Annotated[str, Query(max_length=100)], screen: bool = True,
                             games: bool = True, area: Literal['titles', 'contributors', 'all'] = 'titles') -> dict:
    from core.quick_local import suggestions
    response.headers['Cache-Control'] = 'private, no-store'
    return await suggestions(db, viewer, q.strip(), screen, games, area)

async def quick_search_contributors(
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
    q: Annotated[str, Query(max_length=100)] = '',
    kind: Literal['all', 'people', 'actor', 'staff', 'studio'] = 'all',
    work_domain: Literal['all', 'movies_series', 'game'] = 'all',
    group_people: bool = False,
    unfiltered: bool = False,
    search_id: Annotated[str | None, Query(pattern=r'^[a-zA-Z0-9-]{16,64}$')] = None,
    search_generation: Annotated[int, Query(ge=0, le=9007199254740991)] = 0,
) -> dict:
    term = q.strip()
    grouping = {'group_people': True} if kind == 'people' and group_people else {}
    if len(term) < 2:
        return {'results': {'people': []} if grouping else {'actor': [], 'staff': [], 'studio': []}}
    if unfiltered:
        grouping['expand'] = True
    from core.contributor_search import search_contributors
    from core.game_work import work_context, Priority
    if search_id:
        grouping.update(search_id=search_id, search_generation=search_generation)
    with work_context(Priority.FINISH, f'search-user:{viewer.id}', replace=True):
        return await search_contributors(db, viewer, term, kind, work_domain, **grouping)

async def release_search_demand(
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
    search_id: Annotated[str, Path(pattern=r'^[a-zA-Z0-9-]{16,64}$')],
    generation: Annotated[int, Query(ge=0, le=9007199254740991)],
) -> dict:
    from core.search_demand import release
    await release(db, viewer.id, search_id, generation)
    return {'released': True}

async def people_search(q:str=Query('',max_length=100),db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    term=q.strip()
    if not term:return {'results':[]}
    rows=(await db.execute(select(User,UserProfileData).join(UserProfileData,UserProfileData.user_id==User.id).where(
        UserProfileData.privacy_level==PrivacyLevel.public,
        User.username.ilike(f'%{term}%')
    ).order_by(User.username).limit(24))).all()
    followed=set((await db.execute(select(Follow.following_id).where(Follow.follower_id==viewer.id,
        Follow.following_id.in_([u.id for u,_ in rows])))).scalars()) if rows else set()
    return {'results':[{'id':u.id,'username':u.username,'display_name':u.username,
        'bio':p.bio,'has_avatar':bool(p.avatar_path),'following':u.id in followed,'owner':u.id==viewer.id} for u,p in rows]}

async def follow_person(
    username: str,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
) -> dict:
    from core import profile_social

    target_id = await db.scalar(select(User.id).join(UserProfileData, UserProfileData.user_id == User.id).where(
        User.username == username, UserProfileData.privacy_level == PrivacyLevel.public
    ).with_for_update(of=User, read=True, key_share=True))
    if target_id is None:
        raise HTTPException(404, 'Public profile not found')
    if target_id == viewer.id:
        raise HTTPException(422, 'You cannot follow yourself')
    await profile_social.add_follow(db, background, viewer.id, target_id)
    return {'following':True}

async def unfollow_person(
    username: str,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
) -> dict:
    from core import profile_social

    target_id = await db.scalar(select(User.id).where(User.username == username))
    if target_id is None:
        raise HTTPException(404, 'Profile not found')
    await profile_social.remove_follow(db, background, viewer.id, target_id)
    return {'following':False}

async def library(db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from models.streaming_library import StreamingLibraryIntent

    observed = select(Collection.media_id).join(CollectionFile,
        CollectionFile.collection_id == Collection.id).where(
        Collection.user_id == viewer.id,
        (CollectionFile.source.in_(['stremio', 'nuvio']) | CollectionFile.library_member.is_(True)))
    selected = select(StreamingLibraryIntent.media_id).where(
        StreamingLibraryIntent.user_id == viewer.id,
        StreamingLibraryIntent.desired.is_(True))
    excluded = select(StreamingLibraryIntent.media_id).where(
        StreamingLibraryIntent.user_id == viewer.id,
        StreamingLibraryIntent.desired.is_(False))
    rows = (await db.execute(select(Media).where(
        Media.media_type.in_([MediaType.movie, MediaType.series]),
        or_(Media.id.in_(selected), (Media.id.in_(observed)) & ~Media.id.in_(excluded)),
    ).order_by(Media.title))).scalars().all()
    return {"results":[tracking_projection.media_data(m) for m in rows]}

async def get_library_state(media_id: int, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, "Title not found")
    from core.streaming_library import library_state
    return await library_state(db, viewer.id, media_id)

async def update_library_state(media_id: int, body: LibraryIntentPatch, background_tasks: BackgroundTasks,
                               db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.streaming_library import deliver_library_intent, set_library_intent
    state = await set_library_intent(db, viewer.id, media_id, body.in_library)
    should_deliver = state.pop('_delivery_queued', False)
    if should_deliver:
        background_tasks.add_task(deliver_library_intent, viewer.id, media_id)
    return state

async def retry_library_delivery(media_id: int, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.streaming_library import dispatch_library_deliveries, library_state
    await dispatch_library_deliveries(db, viewer.id, media_id)
    return await library_state(db, viewer.id, media_id)

async def save_external_entry(media_id: int, body: ExternalEntryPatch, background_tasks: BackgroundTasks,
                              db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_tracking_write_user)):
    return await save_entry(media_id, EntryPatch(**body.model_dump(exclude_unset=True)), background_tasks, db, viewer)

async def contributor_portraits(
    kind: Literal['person', 'actor', 'staff'],
    contributor_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user)],
) -> ContributorImages:
    from core.contributor_images import contributor_images
    await catalog_access(db, viewer)
    if int(contributor_key.split(':')[1]) > 2147483647:
        raise HTTPException(422, 'Invalid contributor identifier')
    response.headers['Cache-Control'] = 'private, no-store'
    result = await contributor_images(db, viewer, kind=kind, key=contributor_key)
    if result is None:
        raise HTTPException(404, 'Contributor not found')
    return ContributorImages.model_validate(result)

async def person_tab_availability(
    contributor_key: Annotated[str,Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession,Depends(get_db, scope="function")],
    viewer: Annotated[User | None,Depends(get_optional_user_or_api_key)],
) -> ContributorAvailability:
    return await read_contributor_availability('person',contributor_key,response,db,viewer)

async def studio_tab_availability(
    contributor_key: Annotated[str,Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession,Depends(get_db, scope="function")],
    viewer: Annotated[User | None,Depends(get_optional_user_or_api_key)],
) -> ContributorAvailability:
    return await read_contributor_availability('studio',contributor_key,response,db,viewer)

async def contributor_domain_availability(
    kind: ContributorKind,
    contributor_key: Annotated[str,Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession,Depends(get_db, scope="function")],
    viewer: Annotated[User,Depends(get_current_user_or_api_key)],
) -> ContributorAvailability:
    return await read_contributor_availability(kind,contributor_key,response,db,viewer)

async def read_contributor_availability(kind,contributor_key,response,db,viewer):
    from core.contributor_availability import availability
    await catalog_access(db,viewer)
    if int(contributor_key.split(':')[1])>2147483647:raise HTTPException(422,'Invalid contributor identifier')
    response.headers['Cache-Control']='private, no-store'
    result=await availability(db,viewer,kind=kind,key=contributor_key)
    if result is None:raise HTTPException(404,'Contributor not found')
    return ContributorAvailability.model_validate(result)

async def contributor_episode_credits(
    contributor_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    series_id: Annotated[int, Path(ge=1, le=2147483647)],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user)],
    after_season: Annotated[int | None, Query(ge=0)] = None,
    local_only: bool = False,
) -> ContributorEpisodeCredits:
    from core.contributor_episodes import episode_credits
    await catalog_access(db, viewer)
    if int(contributor_key.split(':')[1]) > 2147483647:
        raise HTTPException(422, 'Invalid contributor identifier')
    response.headers['Cache-Control'] = 'private, no-store'
    return ContributorEpisodeCredits.model_validate(await episode_credits(
        db, viewer, key=contributor_key, series_id=series_id, after_season=after_season, local_only=local_only))

async def contributor_details(
    kind: Literal['actor', 'staff', 'studio', 'person'],
    contributor_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    media_type: ContributorMediaScope = 'all',
    list_scope: ListScope = 'all',
    status: Literal['', 'watching', 'playing', 'played', 'completed', 'planning', 'paused', 'dropped'] = '',
    page: Annotated[int, Query(ge=1, le=500)] = 1,
    cursor: Annotated[str | None, Query(max_length=400)] = None,
    source: Literal['', 'local', 'provider'] = '',
    role: PersonCreditRole | None = None,
    include_tab_snapshot: bool = False,
    defer_cold: bool = False,
    category_candidates: bool = False,
    membership_revision: Annotated[str | None, Query(pattern=r'^[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}:[01]$')] = None,
) -> ContributorPage:
    response.headers['Cache-Control'] = 'private, no-store'
    return await read_contributor_details(db, viewer, kind, contributor_key, media_type=media_type, list_scope=list_scope,
        status=status, page=page, cursor=cursor, source=source, role=role,
        include_tab_snapshot=include_tab_snapshot, category_candidates=category_candidates,
        membership_revision=membership_revision, defer_cold=defer_cold)

async def studio_metadata(
    studio_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
) -> StudioDetail:
    from core.statistics_studios import studio_detail
    await catalog_access(db, viewer)
    if int(studio_key.split(':', 1)[1]) > 2147483647:
        raise HTTPException(422, 'Invalid studio identifier')
    result = await studio_detail(db, studio_key)
    if not result:
        raise HTTPException(404, 'Studio not found')
    return StudioDetail.model_validate(result)

async def staff_metadata(
    person_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
) -> PersonDetail:
    from core.statistics_staff import person_detail
    await catalog_access(db, viewer)
    if int(person_key.split(':', 1)[1]) > 2147483647:
        raise HTTPException(422, 'Invalid person identifier')
    result = await person_detail(db, person_key, show_anime=await anime_is_visible(db))
    if not result:
        raise HTTPException(404, 'Person not found')
    return PersonDetail.model_validate(result)

def encode_activity_cursor(created_at: datetime, row_id: int) -> str:
    raw = f"{created_at.isoformat()}|{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")

def decode_activity_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        timestamp, row_id = raw.rsplit("|", 1)
        value = datetime.fromisoformat(timestamp)
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value, int(row_id)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(422, "Invalid activity cursor")
