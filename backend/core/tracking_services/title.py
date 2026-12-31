# ruff: noqa
from ._shared import *

async def editor_context(media_id: int, db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                         viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    from core.catalog_search import media_is_world_premiere
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, "Title not found")
    if media_is_world_premiere(media):
        raise HTTPException(404, "Title not found")
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, "Title not found")
    from core.tracking_editor import attach_editor_context
    rows = [tracking_projection.media_data(media)]
    await attach_editor_context(db, viewer, rows, media_rows=[media])
    from core.tracking_editor import progress_context
    rows[0].update(await progress_context(db, media, rows[0]['entry']))
    return rows[0]

async def title_seasons(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
        viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], response: Response,
        background_tasks: BackgroundTasks,
        revision: Annotated[str | None, Query(max_length=80)] = None):
    response.headers['Cache-Control'] = 'private, no-store'
    return await read_title_seasons(db, media_id, viewer, background_tasks, revision)

async def title_seasons_fragment(media_id: Annotated[int, Path(gt=0, le=2147483647)], db: ScreenListDB,
        token: Annotated[str | None, Depends(oauth2_scheme_optional)], response: Response,
        background_tasks: BackgroundTasks, revision: Annotated[str | None, Query(max_length=80)] = None) -> dict:
    viewer, remove_specials = None, True
    if token:
        user_id, version = strict_session_claims(token)
        row = (await db.execute(select(User, func.coalesce(TrackingPreferences.remove_specials_seasons, True))
            .options(load_only(User.id, raiseload=True))
            .outerjoin(TrackingPreferences, TrackingPreferences.user_id == User.id)
            .where(User.id == user_id, User.session_version == version))).one_or_none()
        if row is None:
            raise invalid_session()
        user, remove_specials = row
        viewer = _work_user(user)
    data = await read_title_seasons(db, media_id, viewer, background_tasks, revision, fragment=True)
    response.headers['Cache-Control'] = 'private, no-store'
    return {**data, 'signed_in': viewer is not None, 'remove_specials': remove_specials}

async def _season_parent(db, media_id, *, prepared):
    if prepared:
        from core.series_read_model import PARENT_VERSION

        parent = select(Media, PARENT_VERSION).where(Media.id == media_id).execution_options(populate_existing=True)
        media, version = (await db.execute(parent)).one_or_none() or (None, None)
    else:
        media, version = await db.get(Media, media_id), None
    if not media or media.media_type != MediaType.series:
        raise HTTPException(404, 'Series not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Series not found')
    return media, version

async def read_title_seasons(db, media_id, viewer, background_tasks, revision, *, fragment=False):
    from core import series_read_model, series_release_index
    from core.tracking_episode_loading import complete, ensure, fresh, state
    from core.tracking_metadata import SeriesReleaseRows, airtime_cache_needs_refresh, native_show_query

    await catalog_access(db, viewer)
    prepared = True
    media, version = await _season_parent(db, media_id, prepared=True)
    if fresh(media):
        status = {'state': 'ready', 'ready': True, 'pending': False}
    else:
        status = await ensure(db, media, viewer.id if viewer else None,
            wait_for_refresh=airtime_cache_needs_refresh(media, media.status) or
            bool(revision and revision == (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at')))
        if prepared:
            media, version = await _season_parent(db, media_id, prepared=True)
        else:
            await db.refresh(media)
    season_inputs = release_rows = None
    if prepared and status['ready']:
        bundle = await series_read_model.prepared_seasons(db, media, version)
        if bundle is not None:
            payload, season_rows, all_current = bundle
            prepared_releases = series_release_index.PreparedReleaseRows(media, payload)
            if all_current and prepared_releases.ready:
                release_rows = prepared_releases
                season_inputs = (release_rows.show_id, season_rows)
        if season_inputs is None:
            # Reload all catalogue inputs in one snapshot before mixing live
            # positions with season documents and any missing live episode rows.
            from sqlalchemy.exc import InvalidRequestError

            await db.commit()
            try:
                await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
            except InvalidRequestError:
                pass
            await catalog_access(db, viewer)
            media, _ = await _season_parent(db, media_id, prepared=True)
            if complete(media):
                if bundle is None:
                    series_release_index.schedule(background_tasks, db.bind, media.id)
                show_query = native_show_query(media)
                show_id = await db.scalar(show_query) if show_query is not None else None
                release_rows = SeriesReleaseRows(media, show_id=show_id, binding_resolved=True)
                season_inputs = (show_id, None)
            else:
                status = state(False)
    entry = await db.scalar(select(TrackedEntry).where(TrackedEntry.user_id == viewer.id,
        TrackedEntry.media_id == media.id)) if viewer else None
    editor_entry = tracking_projection.entry_data(entry, media, True) if entry else None
    from core.tracking_editor import progress_context
    progress = await progress_context(db, media, editor_entry, release_rows=release_rows) if status['ready'] else {}
    header = {'id': media.id, 'type': media.media_type.value} if fragment else tracking_projection.media_data(media)
    return {**header, 'season_status': status,
        'catalogue_revision': (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'),
        'episodes_loaded': status['ready'], 'seasons': await detail_seasons(db, media, viewer,
            include_episodes=status['ready'], background_tasks=background_tasks, season_inputs=season_inputs,
            release=release_rows.release if release_rows else None),
        'entry': editor_entry, **progress}

async def title(media_id: int, background_tasks: BackgroundTasks,
        db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key),
        episodes: Annotated[bool, Query()] = True):
    return await read_title(db, media_id, viewer, background_tasks, episodes)

async def title_related(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                        viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.media_details import screen_work
    from core.media_related import catalogue_related, fill_screen_related, screen_related
    key = await settings_store.get_user_tmdb_key(db, viewer.id)
    await fill_screen_related(db, media, key)
    work = await screen_work(db, media)
    data = await screen_related(db, media, await catalogue_related(db, work.id if work else None, media.media_type.value,
        all_candidates=True),
        **(await result_filters(db, viewer)))
    if not key:
        data['related_status'] = {'state':'unavailable','retry_after':0,'error':'missing_key'}
    return data

async def title_episode_images(media_id: Annotated[int, Path(gt=0)],
                               db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                               viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    await catalog_access(db, viewer)
    media = await db.get(Media, media_id)
    if not media or media.media_type != MediaType.series:
        raise HTTPException(404, 'Series not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Series not found')
    from core.episode_stills import resolve_missing_stills
    from core.tracking_metadata import episodes_missing_stills
    missing = await episodes_missing_stills(db, media)
    if not missing:
        return {'images': {}}
    tvdb_id = media.tvdb_id
    if not tvdb_id and media.tmdb_id:
        tvdb_id = (await db.execute(select(Show.tvdb_id).where(Show.tmdb_id == media.tmdb_id))).scalars().first()
    images = await resolve_missing_stills(
        db,
        media,
        missing,
        viewer=viewer,
        tvdb_id=tvdb_id,
        get_tvdb_key=settings_store.get_user_tvdb_key,
        get_tmdb_key=settings_store.get_user_tmdb_key,
    )
    return {'images': images}

async def title_social(media_id: Annotated[int, Path(gt=0)],
                       db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    from core import activity_feed
    from core.activity_ratings import attach_series_ratings

    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    followed = select(Follow.following_id).where(Follow.follower_id == viewer.id)
    visible = or_(User.id == viewer.id, (User.id.in_(followed)) & (UserProfileData.privacy_level == PrivacyLevel.public))
    entries = (await db.execute(select(TrackedEntry, User, UserProfileData)
        .join(User, User.id == TrackedEntry.user_id)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where(TrackedEntry.media_id == media_id, visible))).all()
    people = [{'id': user.id, 'username': user.username,
               'display_name': profile.display_name if profile else user.username,
               'has_avatar': bool(profile and profile.avatar_path), 'status': entry.status,
               'score': effective_score(entry.rating_mode, entry.manual_score, entry.season_scores),
               'self': user.id == viewer.id}
              for entry, user, profile in entries]
    status_rank = {status: rank for rank, status in enumerate(('completed', 'watching', 'paused', 'dropped', 'planning'))}
    people.sort(key=lambda person: (status_rank.get(person['status'], len(status_rank)), person['score'] is None, -(person['score'] or 0), not person['self'], (person['display_name'] or person['username']).casefold()))
    activities = None
    activities, _ = await activity_feed.read(db, viewer_id=viewer.id, owner_id=viewer.id,
            screen=True, games=False, title=(media.media_type.value, media_id), limit=30, ratings=False)
    if activities:
        details = tracking_projection.media_data(media)
        for card in activities:
            card['media'] = {**details, 'poster': card['media']['poster']}
    if activities is None:
        activity_rows = (await db.execute(select(TrackingActivity, Media, User, UserProfileData)
            .join(Media, Media.id == TrackingActivity.media_id)
            .join(User, User.id == TrackingActivity.user_id)
            .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
            .where(TrackingActivity.media_id == media_id, TrackingActivity.user_id == viewer.id)
            .order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()).limit(60))).all()
        activities = tracking_projection.activity_data(activity_rows, include_user=True, limit=30)
    following_rows = await activity_feed.screen_title_sources(db, viewer_id=viewer.id,
        kind=media.media_type.value, media_id=media_id)
    if following_rows is None:
        # Keep at most three candidates per person: later status changes must
        # neither hide a season milestone nor drown it in episode/rating traffic.
        allowed = select(User.id).outerjoin(UserProfileData, UserProfileData.user_id == User.id).where(
            User.id.in_(followed), User.id != viewer.id, UserProfileData.privacy_level == PrivacyLevel.public,
        )
        payload = TrackingActivity.payload
        status_event = payload['status_changed'].as_boolean().is_(True) & (
            TrackingActivity.status.in_(('completed', 'dropped', 'paused', 'planning')) |
            ((TrackingActivity.status == 'watching') & payload['started_watching'].as_boolean().is_(True))
        )
        season_event = func.jsonb_array_length(payload['finished_seasons']) > 0
        milestone = case((status_event & (TrackingActivity.status == 'completed'), 'completed'),
                         (season_event, 'season'), else_='status')
        ranked = select(TrackingActivity.id, func.row_number().over(
            partition_by=(TrackingActivity.user_id, milestone),
            order_by=(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()),
        ).label('rank')).where(
            TrackingActivity.media_id == media_id, TrackingActivity.user_id.in_(allowed),
            or_(status_event, season_event),
        ).subquery()
        following_rows = (await db.execute(select(TrackingActivity, User, UserProfileData)
            .join(ranked, (ranked.c.id == TrackingActivity.id) & (ranked.c.rank == 1))
            .join(User, User.id == TrackingActivity.user_id)
            .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
            .order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()))).all()
    following_activities = tracking_projection.following_title_activity(following_rows, media)
    await attach_series_ratings(db, [*activities, *following_activities], entries=(entry for entry, _, _ in entries))
    return {'type': media.media_type.value, 'people': people,
            'activities': activities, 'following_activities': following_activities}

async def title_people(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)],
                       characters: Annotated[bool, Query()] = False,
                       background_tasks: BackgroundTasks = None) -> dict:
    media = await db.get(Media, media_id, options=[undefer(Media.screen_character_observation)])
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.media_credits import fill_screen_credits
    from core.screen_character_art import character_readiness, fill_character_art
    from core.media_details import screen_work, work_details
    from core import movie_read_model, series_read_model
    from core.screen_primary import screen_primary, snapshot_status
    model = movie_read_model if media.media_type == MediaType.movie else series_read_model
    authorize = lambda: catalog_access(db, viewer)
    document = await model.read(db, media_id, authorize)
    observation = document.payload['credit_readiness'] if document else {}
    cutoff = observation.get('ready_until')
    extension_cutoff = observation.get('extension_ready_until')
    credits_current = (cutoff and not snapshot_status(datetime.fromisoformat(cutoff))['pending'] and
        (not observation.get('extension') or
         extension_cutoff and not snapshot_status(datetime.fromisoformat(extension_cutoff))['pending']))
    credits = 'cached' if credits_current else await fill_screen_credits(db, media, viewer.id)
    if credits == 'updated':
        await db.refresh(media, attribute_names=['screen_character_observation'])
        document = await model.read(db, media_id, authorize)
    status = None
    if characters:
        work_id = document.payload['details'].get('catalogue_id') if document else None
        status = character_readiness(media, work_id)
        if status['pending']:
            status = await fill_character_art(db, media, viewer.id)
            document = await model.read(db, media_id, authorize)
    if document:
        if model is series_read_model:
            details, primary, readiness, _ = await series_read_model.unpack(db, media, document)
        else:
            details, primary, readiness, _ = movie_read_model.unpack(document)
    else:
        work = await screen_work(db, media)
        details = await work_details(db, work, extras=False)
        primary, readiness = await screen_primary(db, media, work)
        if background_tasks is not None:
            movie_read_model.schedule(background_tasks, db.bind, media_id, media.media_type)
    if model is series_read_model and credits in ('updated', 'cached'):
        from core.series_metadata_gaps import schedule
        schedule(background_tasks, db.bind, media, details)
    primary_status = ({'state': 'deferred', 'pending': True, 'error': 'unavailable', 'retry_after': 60}
        if credits in ('failed', 'deferred') or (readiness['pending'] and credits != 'unavailable')
        else {'state': 'unavailable' if credits == 'unavailable' else 'ready', 'pending': False})
    return {'people': details['people'], 'organizations': details['organizations'], 'credits_status': credits,
            'character_status': status or character_readiness(media, details.get('catalogue_id')),
            'primary': primary, 'primary_status': primary_status}

async def title_scores(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.external_scores import refresh_score_status
    state = await refresh_score_status(db, media, viewer.id)
    values = {key: value for key, value in tracking_projection.media_data(media).items()
              if key in ('imdb_score', 'rt_critic_score', 'rt_audience_score', 'external_scores_updated_at')}
    return {**values, 'score_status': state}

async def title_background(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                           viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    await catalog_access(db,viewer)
    media=await db.get(Media,media_id)
    if not media or media.media_type not in (MediaType.movie,MediaType.series):raise HTTPException(404,'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):raise HTTPException(404,'Title not found')
    from core.media_images import fill_screen_backdrop,screen_backdrop
    key=await settings_store.get_user_tmdb_key(db,viewer.id if viewer else None)
    await fill_screen_backdrop(db,media,key)
    data=screen_backdrop(media)
    if not key and data['background_status']['state']=='pending':data['background_status']={'state':'unavailable','error':'missing_key','retry_after':0}
    elif not media.tmdb_id and data['background_status']['state']=='pending':data['background_status']={'state':'unavailable','error':'missing_identity','retry_after':0}
    return data

async def title_artwork_preview(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                                viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    await catalog_access(db,viewer)
    media=await db.get(Media,media_id)
    if not media or media.media_type not in (MediaType.movie,MediaType.series):raise HTTPException(404,'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):raise HTTPException(404,'Title not found')
    from core.media_images import fill_artwork_preview,screen_artwork_preview
    viewer_id=viewer.id if viewer else -1
    key=await settings_store.get_user_tmdb_key(db,viewer.id if viewer else None)
    tvdb_key=await settings_store.get_user_tvdb_key(db,viewer_id)
    await fill_artwork_preview(db,media,key,tvdb_key)
    data=screen_artwork_preview(media)
    if not tvdb_key:data['preview_status']={'state':'unavailable'}
    return data

async def title_images(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.media_images import fill_screen_images, screen_images
    key = await settings_store.get_user_tmdb_key(db, viewer.id)
    tvdb_key = await settings_store.get_user_tvdb_key(db, viewer.id)
    await fill_screen_images(db, media, key, tvdb_key)
    data = screen_images(media, {}, allow_stale=not tvdb_key)
    if not tvdb_key:
        data['image_status'] = {'state': 'unavailable', 'error': 'missing_key', 'retry_after': 0}
    return data

async def refresh_episodes(media_id: int, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.tracking_metadata import hydrate_tracking_episodes
    media = await db.get(Media, media_id)
    if not media or media.media_type != MediaType.series:
        raise HTTPException(404, 'Series not found')
    key = await settings_store.get_user_tmdb_key(db, viewer.id)
    tvdb_key = await settings_store.get_user_tvdb_key(db, viewer.id)
    if not key and not tvdb_key:
        raise HTTPException(409, 'Add a metadata provider key in Settings, or ask your administrator, to load episodes')
    try:
        count = await hydrate_tracking_episodes(db, media, key, tvdb_key, force=True)
        await db.commit()
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc))
    except Exception:
        await db.rollback()
        raise HTTPException(502, 'Unable to refresh episode metadata; existing history was preserved')
    return {'episodes': count}

async def released_episodes(db, media):
    from core.tracking_metadata import released_episodes as load_released_episodes
    return await load_released_episodes(db, media)
