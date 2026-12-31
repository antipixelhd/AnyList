from .account_lifecycle import JellyfinQuickConnectPoll, JellyfinQuickConnectStart
# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.delete("/me")
async def delete_user_me(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    if current_user.is_admin:
        total_result = await db.execute(select(func.count()).select_from(User))
        if total_result.scalar_one() > 1:
            admin_result = await db.execute(
                select(func.count()).select_from(User).where(User.is_admin.is_(True))
            )
            if admin_result.scalar_one() <= 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="You are the sole admin. Promote another user to admin before deleting your account.",
                )
    await db.execute(delete(User).where(User.id == current_user.id))
    await db.commit()
    from core import read_model_ram
    read_model_ram.invalidate_auth_user(None, current_user.id)
    return {"status": "account deleted"}

@router.delete("/me/lists/{category}")
async def delete_user_list(
    category: Literal['movies', 'series', 'games'],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: Annotated[User, Depends(get_current_user)],
    confirm: Annotated[Literal['delete'], Query()],
) -> dict[str, str]:
    from core.list_deletion import delete_list_data
    await delete_list_data(db, current_user.id, category)
    await db.commit()
    return {'status': 'deleted', 'category': category}

async def _settings_response(settings: UserSettings, db: AsyncSession) -> schemas.UserSettings:
    result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
    gs = result.scalar_one_or_none()
    return _project_settings_response(settings, gs)

def _project_settings_response(settings: UserSettings, gs: GlobalSettings | None) -> schemas.UserSettings:
    data = schemas.UserSettings.model_validate(settings)
    data.trakt_connected = bool(settings.trakt_access_token)
    data.simkl_connected = bool(settings.simkl_access_token)
    data.mdblist_connected = bool(settings.mdblist_api_key)
    data.bingebase_connected = bool(settings.bingebase_webhook_url or settings.bingebase_api_key)
    data.has_rpdb_key = bool(settings.rpdb_api_key)
    data.has_global_tmdb_key = bool((gs and gs.tmdb_api_key) or app_settings.tmdb_api_key)
    data.has_effective_tmdb_key = bool(settings.tmdb_api_key) or data.has_global_tmdb_key
    data.has_global_tvdb_key = bool((gs and gs.tvdb_api_key) or app_settings.tvdb_api_key)
    data.has_effective_tvdb_key = bool(settings.tvdb_api_key) or data.has_global_tvdb_key
    # Same "all 4 fields set, user config first" rule as _effective_radarr/
    # _effective_sonarr in routers/media.py - inlined rather than imported to
    # avoid a routers.media <-> routers.auth cross-import.
    data.has_effective_radarr = bool(
        all([settings.radarr_url, settings.radarr_token, settings.radarr_root_folder, settings.radarr_quality_profile])
        or (gs and all([gs.radarr_url, gs.radarr_token, gs.radarr_root_folder, gs.radarr_quality_profile]))
    )
    data.has_effective_sonarr = bool(
        all([settings.sonarr_url, settings.sonarr_token, settings.sonarr_root_folder, settings.sonarr_quality_profile])
        or (gs and all([gs.sonarr_url, gs.sonarr_token, gs.sonarr_root_folder, gs.sonarr_quality_profile]))
    )
    return data

@router.get("/settings", response_model=schemas.UserSettings)
async def get_user_settings(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    query = select(UserSettings).where(UserSettings.user_id == current_user.id)
    result = await db.execute(query)
    settings = result.scalar_one_or_none()

    if not settings:
        # Create default settings if they don't exist
        settings = UserSettings(user_id=current_user.id)
        db.add(settings)
        await db.commit()
        await db.refresh(settings)

    return await _settings_response(settings, db)

@router.patch("/settings", response_model=schemas.UserSettings)
async def update_user_settings(
    settings_in: schemas.UserSettings,
    background_tasks: BackgroundTasks = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    from core import tmdb

    query = select(UserSettings).where(UserSettings.user_id == current_user.id)
    result = await db.execute(query)
    settings = result.scalar_one_or_none()

    if not settings:
        settings = UserSettings(user_id=current_user.id)
        db.add(settings)

    # Computed read-only fields; never write them back
    READ_ONLY_FIELDS = {"trakt_connected", "simkl_connected", "mdblist_connected", "bingebase_connected", "has_rpdb_key", "has_global_tmdb_key", "has_effective_tmdb_key", "has_global_tvdb_key", "has_effective_tvdb_key"}
    update_data = {k: v for k, v in settings_in.model_dump(exclude_unset=True).items() if k not in READ_ONLY_FIELDS}

    new_rpdb_key = update_data.get("rpdb_api_key")
    if new_rpdb_key and new_rpdb_key != settings.rpdb_api_key:
        from core import rpdb
        if not await rpdb.validate_api_key(new_rpdb_key):
            raise HTTPException(status_code=400, detail="RPDB could not validate this API key. Check the key and try again.")

    if "tmdb_api_key" in update_data and update_data["tmdb_api_key"]:
        success = await tmdb.validate_api_key(update_data["tmdb_api_key"])
        if not success:
            raise HTTPException(status_code=400, detail="Invalid TMDB API Key")

    # Validate the resulting TVDB key/PIN pair whenever either is touched - but
    # not when the key is being cleared (nothing to validate then).
    tvdb_touched = "tvdb_api_key" in update_data or "tvdb_subscriber_pin" in update_data
    new_tvdb_key = update_data["tvdb_api_key"] if "tvdb_api_key" in update_data else settings.tvdb_api_key
    new_tvdb_pin = update_data["tvdb_subscriber_pin"] if "tvdb_subscriber_pin" in update_data else settings.tvdb_subscriber_pin
    if tvdb_touched and new_tvdb_key:
        from core import tvdb
        if not await tvdb.validate_api_key(new_tvdb_key, pin=new_tvdb_pin or None):
            raise HTTPException(
                status_code=400,
                detail="TVDB rejected the key" + (" / PIN" if new_tvdb_pin else "")
                + ". A subscriber-supported key needs its account PIN; a free project key needs no PIN.",
            )

    if "mdblist_api_key" in update_data and update_data["mdblist_api_key"]:
        from core import mdblist
        if not await mdblist.validate_api_key(update_data["mdblist_api_key"]):
            raise HTTPException(status_code=400, detail="Invalid MDBList API key")

    url_fields = {"radarr_url": "Radarr URL", "sonarr_url": "Sonarr URL", "bingebase_webhook_url": "Bingebase Webhook URL"}
    for field, label in url_fields.items():
        if field in update_data and update_data[field]:
            update_data[field] = await validate_service_url(update_data[field], label)

    new_cloud_connection = bool(update_data.get("mdblist_api_key") and update_data["mdblist_api_key"] != settings.mdblist_api_key)
    for field, value in update_data.items():
        if hasattr(settings, field):
            setattr(settings, field, value)

    from core.cloud_actions import cleanup_disabled_cloud_actions
    await cleanup_disabled_cloud_actions(db, current_user.id, settings)

    await db.commit()
    await db.refresh(settings)
    if new_cloud_connection and background_tasks is not None:
        from core.account_sync import request_automatic_pull
        await request_automatic_pull(db, current_user.id, background_tasks)
    return await _settings_response(settings, db)

@router.get("/connections", response_model=list[schemas.MediaServerConnectionResponse])
async def list_connections(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(MediaServerConnection)
        .where(MediaServerConnection.user_id == current_user.id)
        .order_by(MediaServerConnection.created_at)
    )
    connections = result.scalars().all()
    from models.tracking import StreamBaseline
    baselines = {row.connection_id: row for row in (await db.scalars(select(StreamBaseline).where(
        StreamBaseline.user_id == current_user.id))).all()}
    for conn in connections:
        baseline = baselines.get(conn.id)
        snapshot = (baseline.snapshot or {}) if baseline else {}
        conn.setup_pending = conn.type in ('stremio', 'nuvio') and bool(
            (not baseline and conn.sync_watched) or (baseline is not None and not baseline.approved)
            or snapshot.get('import_session_id') or snapshot.get('import_handoff'))
    return connections

@router.post("/jellyfin/quick-connect/start")
async def start_jellyfin_quick_connect(
    body: JellyfinQuickConnectStart,
    current_user: User = Depends(get_current_user),
):
    from core import jellyfin
    url = await validate_service_url(body.url, "Jellyfin URL")
    try:
        result = await jellyfin.quick_connect_initiate(url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Jellyfin Quick Connect is unavailable or disabled") from exc
    return {"url": url, "code": result.get("Code"), "secret": result.get("Secret"),
            "authenticated": bool(result.get("Authenticated"))}

@router.post("/jellyfin/quick-connect/poll")
async def poll_jellyfin_quick_connect(
    body: JellyfinQuickConnectPoll,
    current_user: User = Depends(get_current_user),
):
    from core import jellyfin
    url = await validate_service_url(body.url, "Jellyfin URL")
    if not body.secret or len(body.secret) > 512:
        raise HTTPException(status_code=400, detail="Invalid Quick Connect secret")
    try:
        result = await jellyfin.quick_connect_poll(url, body.secret)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Unable to poll Jellyfin Quick Connect") from exc
    if result.get("authenticated") and (not result.get("token") or not result.get("user_id")):
        raise HTTPException(status_code=502, detail="Jellyfin returned an incomplete Quick Connect session")
    return result

@router.post("/connections", response_model=schemas.MediaServerConnectionResponse, status_code=201)
async def create_connection(
    body: schemas.MediaServerConnectionCreate,
    background_tasks: BackgroundTasks = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    if body.type not in ("plex", "jellyfin", "emby", "nuvio", "stremio", "arvio"):
        raise HTTPException(
            status_code=400,
            detail="type must be plex, jellyfin, emby, nuvio, stremio, or arvio",
        )
    from core.import_admission import require_import_slot
    await require_import_slot(db, current_user.id)
    validated_url = body.url
    connection_token = body.token
    server_user_id = body.server_user_id
    server_username = body.server_username
    provider_account_id = None
    if body.type == "stremio":
        from core import stremio
        try:
            account = await stremio.validate_auth_key(connection_token)
        except stremio.StremioAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        validated_url = stremio.DEFAULT_URL
        server_user_id = str(account["_id"])
        provider_account_id = server_user_id
        server_username = str(account.get("email") or "Stremio")
    else:
        validated_url = await validate_service_url(
            body.url,
            f"{body.type.capitalize()} URL",
        )
    if body.type == "nuvio":
        from core import nuvio

        profile_id = _parse_nuvio_profile_id(server_user_id)
        await _check_nuvio_session_is_independent(db, validated_url, connection_token)
        try:
            session, profiles = await nuvio.validate_connection(validated_url, connection_token, profile_id)
        except nuvio.NuvioAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        connection_token = session.refresh_token
        server_user_id = str(profile_id)
        server_username = _nuvio_profile_name(profiles, profile_id)
        provider_account_id = session.account_id
        from core.connection_identity import canonical_nuvio_url
        validated_url = canonical_nuvio_url(validated_url)
    elif body.type == "arvio":
        from core import arvio

        profile_id = str(server_user_id or "")
        if not profile_id:
            raise HTTPException(status_code=400, detail="ARVIO profile ID is required")
        try:
            session, profiles = await arvio.validate_connection(validated_url, connection_token, profile_id)
        except arvio.ArvioAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        connection_token = session.refresh_token
        server_user_id = profile_id
        server_username = arvio.get_profile_name(profiles, profile_id)

    plex_auth_token = None
    plex_account_id = None
    plex_machine_identifier = None
    if body.type == "plex":
        plex_auth_token = body.plex_auth_token or None
        plex_account_id = body.plex_account_id or None
        plex_machine_identifier = body.plex_machine_identifier or None
        if plex_machine_identifier:
            dup = await db.execute(
                select(MediaServerConnection).where(
                    MediaServerConnection.user_id == current_user.id,
                    MediaServerConnection.type == "plex",
                    MediaServerConnection.plex_machine_identifier == plex_machine_identifier,
                )
            )
            if dup.scalar_one_or_none():
                raise HTTPException(status_code=409, detail="This Plex server is already connected.")

    if body.type in ("nuvio", "stremio"):
        from core.connection_identity import assert_connection_identity_available
        await db.execute(select(User.id).where(User.id == current_user.id).with_for_update())
        await assert_connection_identity_available(
            db, current_user.id, body.type, provider_account_id,
            validated_url, server_user_id,
        )
    cloud_media_provider = body.type in ("nuvio", "stremio", "arvio")
    conn = MediaServerConnection(
        user_id=current_user.id,
        type=body.type,
        name=body.name,
        url=validated_url,
        token=connection_token,
        server_user_id=server_user_id,
        server_username=server_username,
        provider_account_id=provider_account_id,
        plex_auth_token=plex_auth_token,
        plex_account_id=plex_account_id,
        plex_machine_identifier=plex_machine_identifier,
        sync_collection=body.sync_collection and body.type not in ("plex", "emby"),
        sync_watched=body.sync_watched,
        sync_ratings=body.sync_ratings if not cloud_media_provider else False,
        sync_favorites=body.sync_favorites and body.type in ("stremio", "jellyfin", "emby"),
        sync_playback=body.sync_playback,
        push_watched=body.push_watched,
        libraries_confirmed=cloud_media_provider,
        push_collection=body.push_collection and body.type in ("stremio", "nuvio", "jellyfin"),
        push_playback=body.push_playback and body.type != "arvio",
        push_ratings=body.push_ratings if not cloud_media_provider else False,
        push_favorites=body.push_favorites and body.type in ("stremio", "jellyfin", "emby"),
        auto_sync_interval=body.auto_sync_interval,
        auto_push_interval=body.auto_push_interval,
    )
    db.add(conn)
    await _commit_stream_connection(db)
    await db.refresh(conn)
    if background_tasks is not None and cloud_media_provider:
        from core.account_sync import request_automatic_pull
        await request_automatic_pull(db, current_user.id, background_tasks)
    return conn

@router.patch("/connections/{connection_id}", response_model=schemas.MediaServerConnectionResponse)
async def update_connection(
    connection_id: int,
    body: schemas.MediaServerConnectionUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.id == connection_id,
            MediaServerConnection.user_id == current_user.id,
        )
    )
    conn = result.scalar_one_or_none()
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")

    if conn.type == 'steam':
        raise HTTPException(400, 'Use Steam connection settings to change this connection.')

    if conn.type in ("stremio", "nuvio"):
        from core import stremio, nuvio
        # Delivery workers take this lock before the provider lock. Use the
        # same order so a reset waits for their state commit without deadlock.
        await db.execute(select(User.id).where(User.id == current_user.id).with_for_update())
        provider = stremio if conn.type == "stremio" else nuvio
        async with provider.connection_lock(conn.id):
            await db.refresh(conn)
            return await _update_connection_fields(conn, body, db, current_user)
    return await _update_connection_fields(conn, body, db, current_user)

async def _update_connection_fields(conn, body, db, current_user):
    from core.connection_identity import (
        assert_connection_identity_available, canonical_nuvio_url,
        reset_stream_connection_state,
    )

    previous_account = getattr(conn, "provider_account_id", None)
    previous_profile = conn.server_user_id
    previous_url = conn.url
    update_data = body.model_dump(exclude_unset=True)
    if conn.type == "stremio":
        from core import stremio

        update_data["url"] = stremio.DEFAULT_URL
        candidate_token = update_data.get("token")
        if candidate_token:
            try:
                account = await stremio.validate_auth_key(candidate_token)
            except stremio.StremioAPIError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            update_data["server_user_id"] = str(account["_id"])
            update_data["provider_account_id"] = str(account["_id"])
            update_data["server_username"] = str(account.get("email") or "Stremio")
        else:
            update_data.pop("token", None)
            # Account identity is authenticated, never editable by its display fields.
            update_data.pop("server_user_id", None)
            update_data.pop("server_username", None)
            update_data["provider_account_id"] = previous_account or conn.server_user_id
        update_data["sync_ratings"] = False
        update_data["sync_favorites"] = update_data.get("sync_favorites", conn.sync_favorites)
        update_data["push_ratings"] = False
        update_data["push_favorites"] = update_data.get("push_favorites", conn.push_favorites)
        update_data["push_playback"] = update_data.get("push_playback", conn.push_playback)
        update_data["push_collection"] = update_data.get("push_collection", conn.push_collection)
    else:
        if "url" in update_data and update_data["url"]:
            update_data["url"] = await validate_service_url(
                update_data["url"],
                f"{conn.type.capitalize()} URL",
            )

        if conn.type == "nuvio":
            from core import nuvio

            candidate_url = canonical_nuvio_url(update_data.get("url", conn.url))
            profile_id = _parse_nuvio_profile_id(update_data.get("server_user_id", conn.server_user_id))
            candidate_token = update_data.get("token") or conn.token
            uses_existing_token = candidate_token == conn.token
            await _check_nuvio_session_is_independent(db, candidate_url, candidate_token, conn.id)

            async def _persist_refresh(session: nuvio.NuvioSession) -> None:
                # Persist the rotated token the moment it exists — if the
                # profile lookup that follows fails, the connection must not
                # be left holding a refresh token Nuvio has already redeemed.
                if uses_existing_token:
                    from core.connection_identity import persist_rotated_session
                    await persist_rotated_session(db, conn, session)

            try:
                session, profiles = await nuvio.validate_connection(
                    candidate_url, candidate_token, profile_id, on_refresh=_persist_refresh
                )
            except nuvio.NuvioAPIError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            update_data["token"] = session.refresh_token
            update_data["url"] = candidate_url
            update_data["provider_account_id"] = session.account_id
            # Existing credentials establish the identity of an unbackfilled row.
            if previous_account is None and uses_existing_token:
                previous_account = session.account_id
            update_data["server_user_id"] = str(profile_id)
            update_data["server_username"] = _nuvio_profile_name(profiles, profile_id)
            update_data["sync_ratings"] = False
            update_data["push_ratings"] = False
            update_data["sync_favorites"] = False
            update_data["push_favorites"] = False
            update_data["push_playback"] = update_data.get("push_playback", conn.push_playback)
            update_data["push_collection"] = update_data.get("push_collection", conn.push_collection)
        if conn.type not in ("jellyfin", "nuvio"):
            update_data["push_collection"] = False
        if conn.type in ("emby", "plex"):
            update_data["sync_collection"] = False
        if conn.type not in ("jellyfin", "emby"):
            update_data["sync_favorites"] = update_data["push_favorites"] = False
        if conn.type == "arvio":
            update_data["push_playback"] = False

    if conn.type in ("nuvio", "stremio"):
        account_id = update_data["provider_account_id"]
        await assert_connection_identity_available(
            db, current_user.id, conn.type, account_id,
            update_data.get("url", conn.url),
            update_data.get("server_user_id", conn.server_user_id),
            exclude_connection_id=conn.id,
        )
        old_account = previous_account or (previous_profile if conn.type == "stremio" else None)
        identity_changed = old_account != account_id or (conn.type == "nuvio" and (
            canonical_nuvio_url(previous_url) != update_data["url"]
            or previous_profile != update_data["server_user_id"]
        ))
        if identity_changed:
            await reset_stream_connection_state(db, conn)

    # Re-enabling a watchlist sync direction starts from a clean bootstrap: a
    # baseline recorded under the old settings must not drive deletions.
    for flag in ("plex_sync_watchlist", "plex_push_watchlist"):
        if update_data.get(flag) and not getattr(conn, flag):
            update_data["plex_watchlist_synced_keys"] = None
            break

    for field, value in update_data.items():
        setattr(conn, field, value)

    if conn.type in ("stremio", "nuvio"):
        # Drop queued work as soon as an owner disables its last applicable
        # push direction. The same cleanup also runs from the dispatcher for
        # older rows created before this guard existed.
        from core.stream_actions import cleanup_disabled_stream_actions
        await cleanup_disabled_stream_actions(db, current_user.id)

    await _commit_stream_connection(db)
    await db.refresh(conn)
    return conn

@router.delete("/connections/{connection_id}")
async def delete_connection(
    connection_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.id == connection_id,
            MediaServerConnection.user_id == current_user.id,
        )
    )
    conn = result.scalar_one_or_none()
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    from core.connection_lifecycle import delete_connection as remove_connection
    return await remove_connection(db, conn)

@router.get("/scrobble-connections", response_model=list[schemas.ScrobbleConnectionResponse])
async def list_scrobble_connections(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(ScrobbleConnection)
        .where(ScrobbleConnection.user_id == current_user.id)
        .order_by(ScrobbleConnection.created_at)
    )
    return result.scalars().all()

@router.post("/scrobble-connections", response_model=schemas.ScrobbleConnectionResponse, status_code=201)
async def create_scrobble_connection(
    body: schemas.ScrobbleConnectionCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    if body.type not in ("plex", "jellyfin", "emby"):
        raise HTTPException(status_code=400, detail="type must be plex, jellyfin, or emby")
    conn = ScrobbleConnection(
        user_id=current_user.id,
        type=body.type,
        name=body.name,
        server_user_id=body.server_user_id,
        server_username=body.server_username,
        sync_collection=False,
        sync_watched=body.sync_watched,
        sync_playback=body.sync_playback,
    )
    db.add(conn)
    await db.commit()
    await db.refresh(conn)
    return conn

@router.patch("/scrobble-connections/{connection_id}", response_model=schemas.ScrobbleConnectionResponse)
async def update_scrobble_connection(
    connection_id: int,
    body: schemas.ScrobbleConnectionUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(ScrobbleConnection).where(
            ScrobbleConnection.id == connection_id,
            ScrobbleConnection.user_id == current_user.id,
        )
    )
    conn = result.scalar_one_or_none()
    if not conn:
        raise HTTPException(status_code=404, detail="Scrobble connection not found")
    for field, value in body.model_dump(exclude_unset=True, exclude={"sync_collection"}).items():
        setattr(conn, field, value)
    await db.commit()
    await db.refresh(conn)
    return conn

@router.delete("/scrobble-connections/{connection_id}")
async def delete_scrobble_connection(
    connection_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(ScrobbleConnection).where(
            ScrobbleConnection.id == connection_id,
            ScrobbleConnection.user_id == current_user.id,
        )
    )
    conn = result.scalar_one_or_none()
    if not conn:
        raise HTTPException(status_code=404, detail="Scrobble connection not found")
    await db.delete(conn)
    await db.commit()
    return {"status": "deleted"}

