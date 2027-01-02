# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.get("/me", response_model=schemas.User)
async def read_users_me(current_user: User = Depends(get_current_user)):
    return current_user

class PageDisplaySettings(BaseModel):
    blur_explicit: bool | None = None
    time_format_24h: bool | None = None
    has_rpdb_key: bool = False
    radarr_customize_on_add: bool | None = None
    sonarr_customize_on_add: bool | None = None

class PageContext(BaseModel):
    user: schemas.User
    settings: schemas.UserSettings | PageDisplaySettings | None
    preferences: dict | None
    profile: schemas.UserProfileResponse | None
    notifications: dict | None
    has_streaming_library: bool | None = None
    viewer_revision: str | None = None

class StatisticsPageData(BaseModel):
    status_code: Literal[200, 403, 404]
    data: OverviewResponse | GameStatsResponse | None

class StatisticsPageContext(PageContext):
    statistics: StatisticsPageData

class DetailPageData(BaseModel):
    status_code: int
    data: dict | None

class DetailPageContext(PageContext):
    detail: DetailPageData

class ProfileOverviewPageContext(PageContext):
    overview: DetailPageData

class ContributorPageData(BaseModel):
    status_code: int
    data: ContributorPage | None

class ContributorPageContext(PageContext):
    contributor: ContributorPageData

@router.get('/page-context', response_model=PageContext)
@reader
async def page_context(
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    token: Annotated[str, Depends(oauth2_scheme)],
    response: Response,
    include_notifications: Annotated[bool, Query()] = True,
    include_library_availability: Annotated[bool, Query()] = False,
    library_profile: Annotated[str | None, Query()] = None,
    reuse_viewer: Annotated[bool, Query()] = False,
    viewer_revision: Annotated[str | None, Query(max_length=64)] = None,
) -> PageContext:
    response.headers['Cache-Control'] = 'private, no-store'
    context, _, _, _ = await _page_context(db, strict_session_claims(token), include_notifications,
                                        include_library_availability, library_profile, reuse_viewer, viewer_revision)
    return context

def _json_model_response(payload: BaseModel) -> Response:
    """Serialize a validated page-context envelope directly with pydantic_core's Rust JSON encoder."""
    return Response(
        content=payload.model_dump_json(),
        media_type='application/json',
        headers={'Cache-Control': 'private, no-store'},
    )

@lru_cache(maxsize=64)
def _page_context_base_query(
    include_library_availability: bool,
    has_library_profile: bool,
    reuse_viewer: bool,
    screen_scores: bool,
):
    user_id_param = bindparam('ctx_user_id', type_=Integer)
    session_ver_param = bindparam('ctx_session_version', type_=Integer)
    query = (select(User, UserSettings, TrackingPreferences, GlobalSettings)
        .outerjoin(User.profile).options(contains_eager(User.profile))
        .outerjoin(UserSettings, UserSettings.user_id == User.id)
        .outerjoin(TrackingPreferences, TrackingPreferences.user_id == User.id)
        .outerjoin(GlobalSettings, GlobalSettings.id == 1)
        .where(User.id == user_id_param, User.session_version == session_ver_param))
    if reuse_viewer:
        # PostgreSQL row versions let committed edits invalidate reuse without
        # adding write hooks to settings, profile and tracking preferences.
        versions = [literal_column(f'{model.__tablename__}.xmin::text')
                    for model in (UserSettings, TrackingPreferences, UserProfileData, GlobalSettings)]
        query = query.add_columns(func.md5(func.concat_ws(':', 'viewer-context-v1', User.id, User.session_version,
                                   *(func.coalesce(version, '-') for version in versions))))
        query = query.options(
            load_only(UserSettings.user_id, UserSettings.preferences, UserSettings.blur_explicit,
                      UserSettings.time_format_24h, UserSettings.rpdb_api_key,
                      UserSettings.radarr_customize_on_add, UserSettings.sonarr_customize_on_add),
            load_only(GlobalSettings.image_cache_enabled, GlobalSettings.show_anime,
                      GlobalSettings.enable_logged_out_navigation),
        )
    if screen_scores:
        query = query.add_columns(or_(func.nullif(UserSettings.mdblist_api_key, '').is_not(None),
                                      func.nullif(GlobalSettings.mdblist_api_key, '').is_not(None)))
    if include_library_availability or has_library_profile:
        availability = select(MediaServerConnection.id).where(
            MediaServerConnection.user_id == User.id,
            MediaServerConnection.type.in_(('stremio', 'nuvio', 'jellyfin')),
        ).correlate(User).exists()
        if not include_library_availability:
            availability = case((User.username == bindparam('ctx_library_profile', type_=String), availability))
    else:
        availability = literal_column('NULL')
    return query.add_columns(availability)

@lru_cache(maxsize=128)
def _page_context_cached_statement(
    base_key: tuple[bool, bool, bool, bool],
    attach_key: tuple | None,
    include_notifications: bool,
):
    from core.notification_feed import notification_source_columns

    query = _page_context_base_query(*base_key)
    extra_names = None
    if attach_key is not None:
        tag = attach_key[0]
        user_id_param = bindparam('ctx_user_id', type_=Integer)
        if tag == 'title':
            from core import title_detail_reader
            episodes = attach_key[1]
            include_docs = attach_key[3] if len(attach_key) > 3 else True
            query, extra_names = title_detail_reader.attach_title_read(
                query, bindparam('title_media_id', type_=Integer), user_id_param,
                episodes=episodes, include_docs=include_docs,
            )
        elif tag == 'game':
            from core import game_read_model
            include_quote, include_related, local_igdb = attach_key[1:4]
            meta_only = attach_key[4] if len(attach_key) > 4 else False
            query, extra_names = game_read_model.attach_overview_read(
                query,
                bindparam('overview_work_id', type_=Integer),
                user_id_param,
                bindparam('overview_quote_region', type_=String),
                include_related=include_related,
                include_quote=include_quote,
                local_igdb=local_igdb,
                meta_only=meta_only,
            )
        elif tag == 'profile':
            from core import profile_overview
            query, extra_names = profile_overview.attach_overview_read(
                query, bindparam('overview_username', type_=String), user_id_param, today_param='ctx_today',
            )
        elif tag == 'contributor':
            from core import contributor_career
            (_, kind, key_namespace, role, include_studio_pages, include_tab_snapshot,
             check_screen_pref, slice_studio_page1, allow_stale, skip_career_doc) = attach_key
            query, extra_names = contributor_career.attach_contributor_read(
                query, kind, None, user_id_param, role=role, studio_pages=None,
                include_tab_snapshot=include_tab_snapshot, check_screen_pref=check_screen_pref,
                key_namespace=key_namespace, include_studio_pages=include_studio_pages,
                slice_studio_page1=slice_studio_page1, allow_stale=allow_stale,
                skip_career_doc=skip_career_doc,
            )
        else:
            raise ValueError(f'Unknown page-context attach key: {tag}')
    if include_notifications:
        query = query.add_columns(*notification_source_columns(
            bindparam('ctx_user_id', type_=Integer), bindparam('ctx_now', type_=DateTime),
        ))
    return query, tuple(extra_names) if extra_names is not None else None

@router.get('/page-context/detail/{kind}/{media_id}', response_model=DetailPageContext)
@reader
async def detail_page_context(
    kind: Literal['title', 'game'],
    media_id: Annotated[int, Path(gt=0, le=2147483647)],
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    token: Annotated[str, Depends(oauth2_scheme)],
    response: Response,
    background: BackgroundTasks,
    viewer_revision: Annotated[str | None, Query(max_length=64)] = None,
    country: Annotated[str | None, Query(pattern=r'^[A-Za-z]{2}$')] = None,
    include_requirements: bool = True,
) -> DetailPageContext:
    from core import (catalogue_detail_reader, game_access, game_offers, game_public_detail, game_read_model,
                      read_model_ram, related_read_model, title_detail_reader)
    from core.game_source_cache import utcnow

    response.headers['Cache-Control'] = 'private, no-store'
    session = strict_session_claims(token)
    use_game_attach = kind == 'game'
    use_game_related = use_game_attach
    attach_spec = None
    ram_title_docs = None
    cached_game_doc = None
    cached_game_rel = None
    game_meta_only = False
    if kind == 'title':
        title_flags = (True, True, True, True)
        ram_title_docs = title_detail_reader.ram_cached_title_docs(db, media_id, episodes=False)
        include_docs = ram_title_docs is None
        title_params = {'title_media_id': media_id}
        if include_docs:
            title_params['title_doc_identity'] = str(media_id)
        attach_spec = (('title', False, title_flags, include_docs), title_params)
    elif use_game_attach:
        from core.local_authority import is_local
        local_igdb = is_local('igdb')
        detected_country = game_offers.country_code(country) if isinstance(country, str) else None
        include_quote = country is None or detected_country is not None
        clock = utcnow()
        game_params = {
            'overview_work_id': media_id,
            'overview_dataset_fresh_since': clock - timedelta(days=2),
        }
        if not local_igdb:
            game_params['overview_edition_clock'] = clock
        if include_quote:
            game_params['overview_quote_region'] = detected_country or 'US'
        if read_model_ram.enabled():
            gkey = game_read_model.key(media_id)
            cached_game_doc = read_model_ram.get_document_entry(
                db, gkey.namespace, gkey.identity, gkey.variant, gkey.schema_version,
            )
            if use_game_related:
                rkey = related_read_model.document_key(True, media_id)
                cached_game_rel = read_model_ram.get_document_entry(
                    db, rkey.namespace, rkey.identity, rkey.variant, rkey.schema_version,
                )
            game_meta_only = bool(
                cached_game_doc is not None and (not use_game_related or cached_game_rel is not None)
            )
        attach_spec = (('game', include_quote, use_game_related, local_igdb, game_meta_only), game_params)
    context_result = await _page_context(
        db, session, True, kind == 'title', None, True, viewer_revision,
        screen_scores=kind == 'title', attach_spec=attach_spec)
    if attach_spec is not None:
        context, viewer, _, scores_configured, extra_values, extra_names = context_result
    else:
        context, viewer, _, scores_configured = context_result
        extra_values = extra_names = None
    try:
        if kind == 'title':
            prefetched = ((title_detail_reader.unpack_attached_title(extra_values, extra_names),)
                          if extra_values is not None else None)
            data = await title_detail_reader.read_title(
                db, media_id, viewer, background, episodes=False, profile_loaded=True,
                scores_configured=scores_configured, prefetched=prefetched,
                tvdb_configured=getattr(prefetched[0], 'tvdb_configured', None) if prefetched else None,
                has_streaming_library=context.has_streaming_library,
                ram_docs=ram_title_docs,
            )
        elif game_access.allowed(viewer):
            prefetched = ((await game_read_model.unpack_attached_overview(
                db, extra_values, extra_names, viewer.id, include_related=use_game_related,
                cached_doc=cached_game_doc, cached_rel=cached_game_rel, meta_only=game_meta_only),)
                if use_game_attach and extra_values is not None else None)
            data = await catalogue_detail_reader.read_media_detail(
                db, media_id, viewer, background, country=country, compact_redirect=True,
                include_requirements=include_requirements, prefetched=prefetched,
            )
        else:
            # A public document miss needs its own repeatable-read transaction for publication.
            await db.commit()
            data = await game_public_detail.read(db, media_id, viewer, country=country,
                                                include_requirements=include_requirements)
        if kind == 'game' and data.get('type') != 'game':
            raise HTTPException(404, 'Game not found')
        detail = DetailPageData(status_code=200, data=data)
    except HTTPException as error:
        # A detail failure does not invalidate the already authorized shell.
        detail = DetailPageData(status_code=error.status_code, data=None)
    return _json_model_response(DetailPageContext(**dict(context), detail=detail))

@router.get('/page-context/contributor/{kind}/{contributor_key}', response_model=ContributorPageContext)
@reader
async def contributor_page_context(
    kind: Literal['person', 'studio'],
    contributor_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    token: Annotated[str, Depends(oauth2_scheme)],
    response: Response,
    viewer_revision: Annotated[str | None, Query(max_length=64)] = None,
    media_type: ContributorMediaScope | None = None,
    list_scope: ListScope = 'all',
    page: Annotated[int, Query(ge=1, le=500)] = 1,
    cursor: Annotated[str | None, Query(max_length=400)] = None,
    source: Literal['', 'local', 'provider'] = '',
    role: PersonCreditRole | None = None,
    defer_cold: bool = False,
) -> ContributorPageContext:
    from core import contributor_career, contributor_evidence as evidence
    from core.contributor_details import contributor_route_key, read_contributor_details, studio_page_slots
    from core.game_access import allowed

    response.headers['Cache-Control'] = 'private, no-store'
    session = strict_session_claims(token)
    valid_id = int(contributor_key.split(':', 1)[1]) <= 2147483647
    can_attach = valid_id and media_type != 'game'
    attach_spec = None
    ram_career_hit = None
    if can_attach:
        effective_scope = media_type or 'all'
        provider_timeline = kind == 'studio' and source != 'local' and list_scope != 'in'
        try:
            studio_pages = studio_page_slots(effective_scope, cursor) if provider_timeline else []
        except (ValueError, TypeError):
            can_attach = False
        else:
            key_namespace, raw_id, route_native = contributor_route_key(kind, contributor_key)
            include_studio_pages = bool(studio_pages)
            allow_stale = contributor_career._career_swr_enabled()
            ram_career_hit = contributor_career.ram_cached_career(
                db, kind, key_namespace, raw_id, route_native, include_studio_pages=include_studio_pages,
            )
            skip_career_doc = ram_career_hit is not None
            slice_studio_page1 = bool(
                not skip_career_doc and kind == 'studio' and include_studio_pages and cursor is None
                and list_scope == 'all' and source != 'local'
                and effective_scope in ('all', 'movie', 'series')
            )
            contrib_params = {
                'contrib_route_key': raw_id,
                'contrib_route_native': route_native,
                'contrib_now': evidence.now(),
            }
            if skip_career_doc:
                doc_identity, cached_payload, _cached_stale = ram_career_hit
                cached_career = cached_payload['career']
                contrib_params['cached_doc_identity'] = doc_identity
                contrib_params['cached_show_anime'] = bool(cached_career.get('show_anime', True))
                if kind != 'studio':
                    pn = cached_career.get('person_native')
                    contrib_params['cached_person_native'] = str(pn) if pn is not None else None
                if not include_studio_pages:
                    contrib_params['ram_need_lib'] = contributor_career._ram_needs_lib(cached_career, kind, role)
                m_ids, mv_tmdbs, sr_tmdbs = contributor_career.extract_overlay_ids(
                    cached_career, role if kind == 'person' else None,
                )
                contrib_params['overlay_media_ids'] = m_ids
                contrib_params['overlay_movie_tmdbs'] = mv_tmdbs
                contrib_params['overlay_series_tmdbs'] = sr_tmdbs
            else:
                if include_studio_pages:
                    contrib_params['contrib_timeline_slots'] = list(studio_pages)
                if slice_studio_page1:
                    contrib_params['contrib_media_type'] = effective_scope
            attach_spec = (
                ('contributor', kind, key_namespace, role, include_studio_pages, True,
                 media_type is None, slice_studio_page1, allow_stale, skip_career_doc),
                contrib_params,
            )
    context_result = await _page_context(db, session, True, False, None, True, viewer_revision, attach_spec=attach_spec)
    if attach_spec is not None:
        context, viewer, prefs, _, extra_values, extra_names = context_result
    else:
        context, viewer, prefs, _ = context_result
        extra_values = extra_names = None
    if media_type is None:
        media_type = 'game' if allowed(viewer) and prefs and not prefs.show_movies_series and prefs.show_games else 'all'
    extra_opts = {}
    if can_attach and media_type != 'game' and extra_values is not None:
        prefetched_career, prefetched_tmdb_key = contributor_career.unpack_attached_contributor(
            extra_values, extra_names, db=db, kind=kind, role=role, ram_hit=ram_career_hit,
        )
        db.info[f'tmdb_key_{viewer.id}'] = prefetched_tmdb_key
        if ram_career_hit is not None and prefetched_career[1] is None:
            # RAM entry failed SQL identity/show_anime validation; fall back to normal SQL read.
            prefetched_career = None
        extra_opts = {'prefetched_career': prefetched_career, 'prefetched_tmdb_key': prefetched_tmdb_key}
    try:
        data = await read_contributor_details(db, viewer, kind, contributor_key, media_type=media_type,
            list_scope=list_scope, page=page, cursor=cursor, source=source, role=role,
            include_tab_snapshot=True, category_candidates=media_type != 'game', defer_cold=defer_cold, **extra_opts)
        contributor = ContributorPageData(status_code=200, data=data)
    except HTTPException as error:
        contributor = ContributorPageData(status_code=error.status_code, data=None)
    return _json_model_response(ContributorPageContext(**dict(context), contributor=contributor))

@router.get('/page-context/profile/{username}', response_model=ProfileOverviewPageContext)
@reader
async def profile_overview_page_context(
    username: str,
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    token: Annotated[str, Depends(oauth2_scheme)],
    response: Response,
    background: BackgroundTasks,
    include_notifications: bool = True,
    include_library_availability: bool = False,
    viewer_revision: Annotated[str | None, Query(max_length=64)] = None,
) -> ProfileOverviewPageContext:
    from core import profile_overview

    response.headers['Cache-Control'] = 'private, no-store'
    session = strict_session_claims(token)
    profile_flags = (True, True, True)
    profile_params = {'overview_username': username}
    if profile_flags[2]:
        profile_params['ctx_today'] = date.today()
    context, viewer, preferences, _, extra_values, extra_names = await _page_context(
        db, session, include_notifications, False,
        username if include_library_availability else None, True, viewer_revision,
        attach_spec=(('profile', profile_flags), profile_params),
    )
    overview_tasks = BackgroundTasks()
    try:
        prefetched = ((profile_overview.unpack_attached_overview(extra_values, extra_names),)
                      if extra_values is not None else None)
        data = await profile_overview.read(
            db, overview_tasks, username, viewer,
            preferences is None or preferences.show_movies_series is not False,
            preferences is None or preferences.show_games is not False,
            prefetched,
        )
        overview = DetailPageData(status_code=200, data=data)
    except HTTPException as error:
        # A profile-level denial does not revoke the current viewer's session.
        overview = DetailPageData(status_code=error.status_code, data=None)
    except Exception:
        logger.exception('Profile Overview unavailable after viewer validation')
        overview = DetailPageData(status_code=503, data=None)
    else:
        background.tasks.extend(overview_tasks.tasks)
    return _json_model_response(ProfileOverviewPageContext(**dict(context), overview=overview))

@router.get('/page-context/statistics/{username}', response_model=StatisticsPageContext)
@reader
async def statistics_page_context(
    username: str,
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    token: Annotated[str, Depends(oauth2_scheme)],
    response: Response,
    domain: Literal['screen', 'game'] = 'screen',
    media_type: MediaScope = 'all',
    section: GameStatsSection | ScreenStatsSection = 'overview',
    sort: GameStatsSort = 'count',
    include_notifications: bool = True,
    include_library_availability: bool = False,
    reuse_viewer: Annotated[bool, Query()] = False,
    viewer_revision: Annotated[str | None, Query(max_length=64)] = None,
) -> StatisticsPageContext:
    from core import game_access, game_statistics, statistics_snapshots

    response.headers['Cache-Control'] = 'private, no-store'
    context, current_user, _, _ = await _page_context(db, strict_session_claims(token), include_notifications,
                                                False, username if include_library_availability else None,
                                                reuse_viewer, viewer_revision)
    try:
        if domain == 'game':
            game_access.require(current_user)
            game_section = section if section in ('overview', 'genres', 'developers', 'publishers', 'actors', 'staff') else 'overview'
            data = GameStatsResponse.model_validate(await game_statistics.read(
                db, username, current_user, game_section, sort=sort, include_sorts=game_section != 'overview'))
        else:
            screen_section = section if section in ('overview', 'genres', 'actors', 'studios', 'staff') else 'overview'
            data = OverviewResponse.model_validate(
                await statistics_snapshots.read_overview(
                    db, username, current_user, media_type, section=screen_section
                )
            )
        statistics = StatisticsPageData(status_code=200, data=data)
    except HTTPException as error:
        if error.status_code not in (403, 404):
            raise
        # A denied target keeps its page status without invalidating the viewer's session.
        statistics = StatisticsPageData(status_code=error.status_code, data=None)
    return _json_model_response(StatisticsPageContext(**dict(context), statistics=statistics))

async def _page_context(
    db: AsyncSession, session: tuple[int, int], include_notifications: bool,
    include_library_availability: bool, library_profile: str | None,
    reuse_viewer: bool, known_revision: str | None, *, screen_scores: bool = False,
    attach=None, attach_spec: tuple[tuple, dict] | None = None,
):
    from core.notification_feed import NotificationSources, notification_feed, notification_source_columns
    from core.profile_images import configured_background_url
    from core.viewer_preferences import preference_data

    user_id, session_version = session
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    has_library_profile = library_profile is not None and not include_library_availability
    base_key = (include_library_availability, has_library_profile, reuse_viewer, screen_scores)
    base_params = {'ctx_user_id': user_id, 'ctx_session_version': session_version}
    if has_library_profile:
        base_params['ctx_library_profile'] = library_profile
    sources = None
    has_attach = attach is not None or attach_spec is not None
    if attach is not None:
        base_query = _page_context_base_query(*base_key)
        query, extra_names = attach(base_query)
        extra_count = len(extra_names)
        exec_params = dict(base_params)
        if include_notifications:
            try:
                notif_query = query.add_columns(*notification_source_columns(
                    bindparam('ctx_user_id', type_=Integer), bindparam('ctx_now', type_=DateTime),
                ))
                row = (await db.execute(notif_query, {**exec_params, 'ctx_now': now})).one_or_none()
            except SQLAlchemyError:
                logger.exception('Optional notification source checks unavailable')
                await db.rollback()
                row = (await db.execute(query, exec_params)).one_or_none()
            else:
                if row is not None:
                    *row, source_reviews, source_failures, source_drafts = row
                    sources = NotificationSources(source_reviews, source_failures, source_drafts)
        else:
            row = (await db.execute(query, exec_params)).one_or_none()
    else:
        attach_key, attach_params = attach_spec if attach_spec is not None else (None, {})
        base_query = _page_context_base_query(*base_key)
        exec_params = {**base_params, **attach_params}
        if include_notifications:
            query, extra_names = _page_context_cached_statement(base_key, attach_key, True)
            extra_count = len(extra_names) if extra_names else 0
            try:
                row = (await db.execute(query, {**exec_params, 'ctx_now': now})).one_or_none()
            except SQLAlchemyError:
                logger.exception('Optional notification source checks unavailable')
                await db.rollback()
                fallback_query, extra_names = _page_context_cached_statement(base_key, attach_key, False)
                extra_count = len(extra_names) if extra_names else 0
                row = (await db.execute(fallback_query, exec_params)).one_or_none()
            else:
                if row is not None:
                    *row, source_reviews, source_failures, source_drafts = row
                    sources = NotificationSources(source_reviews, source_failures, source_drafts)
        else:
            query, extra_names = _page_context_cached_statement(base_key, attach_key, False)
            extra_count = len(extra_names) if extra_names else 0
            row = (await db.execute(query, exec_params)).one_or_none()
    if row is None:
        raise invalid_session()
    extra_values = None
    if extra_count:
        extra_values = tuple(row[-extra_count:])
        row = row[:-extra_count]
    current_user, settings, prefs, global_settings, *optional, has_library = row
    revision = optional[0] if reuse_viewer and settings else None
    _work_user(current_user)
    settings_data = None
    if not reuse_viewer:
        # Preserve default initialization for callers of the legacy full settings contract.
        settings_data = (_project_settings_response(settings, global_settings) if settings
                         else await get_user_settings(db, current_user))
    profile_data = preferences = None
    if revision is None or revision != known_revision:
        if reuse_viewer:
            settings_data = PageDisplaySettings(
                blur_explicit=settings.blur_explicit, time_format_24h=settings.time_format_24h,
                has_rpdb_key=bool(settings.rpdb_api_key),
                radarr_customize_on_add=settings.radarr_customize_on_add,
                sonarr_customize_on_add=settings.sonarr_customize_on_add,
            ) if settings else PageDisplaySettings()
        profile = current_user.profile
        profile_data = schemas.UserProfileResponse.model_validate(profile) if profile else schemas.UserProfileResponse()
        if profile:
            profile_data.background_url = configured_background_url(profile, global_settings)
            if profile.avatar_path:
                profile_data.avatar_url = f'/profile/avatar/{current_user.id}'
        preferences = preference_data(prefs, settings)
    result = PageContext(user=schemas.User.model_validate(current_user), settings=settings_data,
        preferences=preferences, profile=profile_data, notifications=None,
        has_streaming_library=has_library, viewer_revision=revision)
    scores_configured = optional[-1] if screen_scores else None
    if sources is not None:
        try:
            result.notifications = await notification_feed(db, result.user.id, prefs, sources=sources, now=now)
        except Exception:
            logger.exception('Optional page notifications unavailable')
            await db.rollback()
            extra_values = None
            current_user = (await db.execute(base_query, base_params)).one_or_none()
            if current_user is None:
                raise invalid_session()
            current_user, _, prefs, *_ = current_user
    if has_attach:
        return result, current_user, prefs, scores_configured, extra_values, extra_names
    return result, current_user, prefs, scores_configured

