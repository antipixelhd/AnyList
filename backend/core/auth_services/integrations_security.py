# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.post("/change-password")
async def change_password(
    password_in: schemas.PasswordUpdate,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: Annotated[User, Depends(get_current_user)],
    token: Annotated[str, Depends(oauth2_scheme)],
) -> dict[str, str]:
    current_user = (await db.execute(select(User).where(User.id == current_user.id)
                                    .with_for_update().execution_options(populate_existing=True))).scalar_one()
    require_account_proof(current_user, password_in.current_password, token)
    current_user.password_hash = get_password_hash(password_in.new_password)
    revoke_sessions(current_user)
    await invalidate_account_links(db, current_user.id)
    await db.commit()
    return {"status": "password updated"}

@router.get("/account-security")
async def account_security_status(
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: Annotated[User, Depends(get_current_user)],
    token: Annotated[str, Depends(oauth2_scheme)],
) -> dict:
    linked = (await db.execute(select(OidcIdentity.id).where(OidcIdentity.user_id == current_user.id))).first() is not None
    fresh = False
    try:
        require_account_proof(current_user, None, token)
        fresh = True
    except HTTPException:
        pass
    return {"oidc_linked": linked, "oidc_fresh": fresh,
            "oidc_enabled": app_settings.oidc_enabled, "provider_name": app_settings.oidc_provider_name,
            "smtp_configured": bool(app_settings.smtp_address)}

@router.post("/change-email")
@limiter.limit("5/hour")
async def request_email_change(
    request: Request,
    body: schemas.EmailChangeRequest,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: Annotated[User, Depends(get_current_user)],
    token: Annotated[str, Depends(oauth2_scheme)],
) -> dict[str, str]:
    if not app_settings.smtp_address:
        raise HTTPException(status_code=503, detail="Email delivery is unavailable. Contact an administrator")
    user = (await db.execute(select(User).where(User.id == current_user.id).with_for_update()
                            .execution_options(populate_existing=True))).scalar_one()
    require_account_proof(user, body.current_password, token)
    email = str(body.email).strip().lower()
    if email == user.email:
        raise HTTPException(status_code=400, detail="This is already your email address")
    duplicate = (await db.execute(select(User.id).where(func.lower(func.trim(User.email)) == email))).first()
    if duplicate:
        raise HTTPException(status_code=409, detail="This email address is already in use")
    await db.execute(delete(EmailChangeToken).where(EmailChangeToken.user_id == user.id))
    raw_token = generate_opaque_token()
    db.add(EmailChangeToken(user_id=user.id, token_hash=hash_opaque_token(raw_token), email=email,
                           previous_email=user.email, session_version=user.session_version or 0))
    try:
        await send_email_change_email(email, raw_token)
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Could not send the confirmation email. Please try again")
    await db.commit()
    return {"message": "Check your new email address to confirm the change."}

@router.post("/confirm-email-change")
@limiter.limit("10/minute")
async def confirm_email_change(
    request: Request,
    body: schemas.EmailChangeConfirmation,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> dict[str, str]:
    digest = hash_opaque_token(body.token)
    record = (await db.execute(select(EmailChangeToken).where(EmailChangeToken.token_hash == digest))).scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=400, detail="This confirmation link is invalid or has expired")
    user = (await db.execute(select(User).where(User.id == record.user_id).with_for_update()
                            .execution_options(populate_existing=True))).scalar_one_or_none()
    record = (await db.execute(select(EmailChangeToken).where(EmailChangeToken.token_hash == digest)
                              .execution_options(populate_existing=True))).scalar_one_or_none()
    if (user is None or record is None or record.previous_email != user.email
            or record.session_version != user.session_version
            or datetime.now(timezone.utc) - record.created_at.replace(tzinfo=timezone.utc) > timedelta(hours=1)):
        raise HTTPException(status_code=400, detail="This confirmation link is invalid or has expired")
    await invalidate_account_links(db, user.id)
    if not user.oidc_login_email:
        user.oidc_login_email = user.email
    user.email = record.email
    user.email_confirmed = True
    revoke_sessions(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="This email address is already in use")
    return {"message": "Email address changed. Sign in again."}

@router.post("/api-key/regenerate", response_model=schemas.User)
async def regenerate_api_key(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    current_user.api_key = security.generate_opaque_token()
    await db.commit()
    await db.refresh(current_user)
    return current_user

@router.post("/test-tmdb")
async def test_tmdb(
    body: schemas.ApiKeyTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import tmdb
    _prevent_sensitive_response_caching(response)
    success = await tmdb.validate_api_key(body.key.get_secret_value())
    if not success:
        raise HTTPException(status_code=400, detail="Invalid TMDB API Key")
    return {"status": "ok", "message": "TMDB API key is valid."}

@router.post("/test-mdblist")
async def test_mdblist(
    body: schemas.ApiKeyTestRequest,
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
):
    from core import mdblist

    _prevent_sensitive_response_caching(response)
    if not await mdblist.validate_api_key(body.key.get_secret_value()):
        raise HTTPException(status_code=400, detail="Invalid MDBList API key")
    return {"status": "ok", "message": "MDBList API key is valid."}

@router.post("/test-rpdb")
async def test_rpdb(
    body: schemas.ApiKeyTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import rpdb
    _prevent_sensitive_response_caching(response)
    return {"success": await rpdb.validate_api_key(body.key.get_secret_value())}

@router.post("/test-tvdb")
async def test_tvdb(
    body: schemas.ApiKeyTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import tvdb
    _prevent_sensitive_response_caching(response)
    pin = body.pin.get_secret_value() if body.pin else None
    success = await tvdb.validate_api_key(body.key.get_secret_value(), pin=pin)
    if not success:
        raise HTTPException(
            status_code=400,
            detail="TVDB rejected the key" + (" / PIN" if pin else "")
            + ". A subscriber-supported key needs its account PIN; a free project key needs no PIN.",
        )
    return {"status": "ok", "message": "TVDB API key is valid."}

@router.post("/test-jellyfin")
async def test_jellyfin(
    body: schemas.ServiceConnectionTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import jellyfin
    _prevent_sensitive_response_caching(response)
    url = await validate_service_url(body.url, "Jellyfin URL")
    success = await jellyfin.validate_connection(
        url,
        body.token.get_secret_value(),
        body.user_id,
    )
    if not success:
        raise HTTPException(status_code=400, detail="Failed to connect to Jellyfin or invalid User ID")
    return {"status": "ok"}

@router.post("/test-emby")
async def test_emby(
    body: schemas.ServiceConnectionTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import emby
    _prevent_sensitive_response_caching(response)
    url = await validate_service_url(body.url, "Emby URL")
    success = await emby.validate_connection(
        url,
        body.token.get_secret_value(),
        body.user_id,
    )
    if not success:
        raise HTTPException(status_code=400, detail="Failed to connect to Emby or invalid User ID")
    return {"status": "ok"}

@router.post("/test-plex")
async def test_plex(
    body: schemas.ServiceConnectionTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import plex
    _prevent_sensitive_response_caching(response)
    url = await validate_service_url(body.url, "Plex URL")
    success = await plex.validate_connection(url, body.token.get_secret_value())
    if not success:
        raise HTTPException(status_code=400, detail="Failed to connect to Plex")
    return {"status": "ok"}

async def _get_plex_client_identifier(db: AsyncSession) -> str:
    """Return this instance's stable X-Plex-Client-Identifier, generating and
    persisting one on first use."""
    gs = (await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))).scalar_one_or_none()
    if gs is None:
        gs = GlobalSettings(id=1)
        db.add(gs)
    if not gs.plex_client_identifier:
        gs.plex_client_identifier = f"scrob-{secrets.token_hex(12)}"
        await db.commit()
    return gs.plex_client_identifier

@router.post("/plex/pin/start")
async def plex_pin_start(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Begin the "Login with Plex" flow. Returns a PIN code, the URL the user
    opens to authorize it, and the poll interval."""
    from core import plex

    client_id = await _get_plex_client_identifier(db)
    try:
        pin = await plex.create_auth_pin(client_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach plex.tv: {exc}")

    _PLEX_PIN_CACHE[current_user.id] = {
        "pin_id": pin["id"],
        "client_id": client_id,
        "created_at": datetime.now(timezone.utc),
    }
    return {
        "pin_id": pin["id"],
        "auth_url": plex.build_auth_url(client_id, pin["code"]),
        "interval": 2,
    }

@router.post("/plex/pin/poll")
async def plex_pin_poll(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Check whether the user has authorized the PIN. While pending, returns
    {status: "pending"}. Once claimed, returns the Plex account plus every server
    it can reach, each with a ready-to-use URL and token for the connection form."""
    from core import plex

    entry = _PLEX_PIN_CACHE.get(current_user.id)
    if not entry:
        raise HTTPException(status_code=400, detail="No pending Plex login. Start again.")
    if datetime.now(timezone.utc) - entry["created_at"] > _PLEX_PIN_TTL:
        _PLEX_PIN_CACHE.pop(current_user.id, None)
        raise HTTPException(status_code=400, detail="Plex login expired. Start again.")

    try:
        auth_token = await plex.poll_auth_pin(entry["client_id"], entry["pin_id"])
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach plex.tv: {exc}")
    if not auth_token:
        return {"status": "pending"}

    _PLEX_PIN_CACHE.pop(current_user.id, None)

    account = await plex.get_account(entry["client_id"], auth_token)
    if not account:
        raise HTTPException(status_code=502, detail="Plex authorized but the account could not be read.")

    try:
        servers = await plex.get_servers(entry["client_id"], auth_token)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not list Plex servers: {exc}")

    resolved = []
    for server in servers:
        probe = await plex.resolve_connections(server)
        if not probe["connections"]:
            continue
        resolved.append({
            "name": server["name"],
            "machine_identifier": server["machine_identifier"],
            "owned": server["owned"],
            "token": server["access_token"],
            "url": probe["recommended"],
            "connections": probe["connections"],
        })

    return {
        "status": "connected",
        "account": account,
        "auth_token": auth_token,
        "servers": resolved,
    }

@router.post("/stremio/link/start")
async def start_stremio_link(
    current_user: User = Depends(get_current_user),
):
    from core import stremio

    try:
        link = await stremio.create_link_code()
    except stremio.StremioAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {
        "code": link["code"],
        "link": link["link"],
        "qrcode": link["qrcode"],
    }

@router.post("/stremio/link/poll")
async def poll_stremio_link(
    body: schemas.StremioLinkPollRequest,
    background_tasks: BackgroundTasks = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    from core import stremio
    from core.connection_identity import (
        assert_connection_identity_available, reset_stream_connection_state,
    )

    existing = None
    if body.connection_id is not None:
        existing = (await db.execute(select(MediaServerConnection).where(
            MediaServerConnection.id == body.connection_id,
            MediaServerConnection.user_id == current_user.id,
            MediaServerConnection.type == "stremio",
        ))).scalar_one_or_none()
        if existing is None:
            raise HTTPException(status_code=404, detail="Stremio connection not found")

    try:
        auth_key = await stremio.read_link_code(body.code)
        if auth_key is None:
            return {"status": "pending"}
        account = await stremio.validate_auth_key(auth_key)
    except stremio.StremioAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if existing:
        await db.execute(select(User.id).where(User.id == current_user.id).with_for_update())
        async with stremio.connection_lock(existing.id):
            await db.refresh(existing)
            await assert_connection_identity_available(
                db, current_user.id, "stremio", str(account["_id"]),
                stremio.DEFAULT_URL, str(account["_id"]),
                exclude_connection_id=existing.id,
            )
            if (getattr(existing, "provider_account_id", None) or existing.server_user_id) != str(account["_id"]):
                await reset_stream_connection_state(db, existing)
            # Request defaults only apply to a new connection, not reconnects.
            existing.token = auth_key
            existing.provider_account_id = str(account["_id"])
            existing.server_user_id = str(account["_id"])
            existing.server_username = str(account.get("email") or "Stremio")
            await _commit_stream_connection(db)
            await db.refresh(existing)
        return {
            "status": "connected",
            "connection": schemas.MediaServerConnectionResponse.model_validate(existing),
        }

    from core.import_admission import require_import_slot
    await require_import_slot(db, current_user.id)
    await assert_connection_identity_available(
        db, current_user.id, "stremio", str(account["_id"]),
        stremio.DEFAULT_URL, str(account["_id"]),
    )
    connection = MediaServerConnection(
        user_id=current_user.id,
        type="stremio",
        name=body.name.strip() or "Stremio",
        url=stremio.DEFAULT_URL,
        token=auth_key,
        server_user_id=str(account["_id"]),
        provider_account_id=str(account["_id"]),
        server_username=str(account.get("email") or "Stremio"),
        libraries_confirmed=True,
        sync_collection=body.sync_collection,
        sync_watched=body.sync_watched,
        sync_ratings=False,
        sync_favorites=body.sync_favorites,
        sync_playback=body.sync_playback,
        push_collection=body.push_collection,
        push_watched=body.push_watched,
        push_ratings=False,
        push_favorites=body.push_favorites,
        push_playback=body.push_playback,
        auto_sync_interval=body.auto_sync_interval,
        auto_push_interval=body.auto_push_interval,
    )
    db.add(connection)
    await _commit_stream_connection(db)
    await db.refresh(connection)
    if background_tasks is not None:
        from core.account_sync import request_automatic_pull
        await request_automatic_pull(db, current_user.id, background_tasks)
    return {
        "status": "connected",
        "connection": schemas.MediaServerConnectionResponse.model_validate(connection),
    }

@router.post("/nuvio-login")
async def login_nuvio(
    body: schemas.NuvioLoginRequest,
    current_user: User = Depends(get_current_user),
):
    from core import nuvio

    url = await validate_service_url(body.url, "Nuvio URL")
    try:
        session, profiles = await nuvio.authenticate(url, body.email, body.password)
    except nuvio.NuvioAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "url": url,
        "refresh_token": session.refresh_token,
        "profiles": profiles,
    }

@router.post("/test-nuvio")
async def test_nuvio(
    body: schemas.NuvioConnectionTestRequest,
    current_user: User = Depends(get_current_user),
):
    from core import nuvio

    url = await validate_service_url(body.url, "Nuvio URL")
    profile_id = _parse_nuvio_profile_id(str(body.profile_id))
    try:
        session, profiles = await nuvio.validate_connection(url, body.token, profile_id)
    except nuvio.NuvioAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "status": "ok",
        "message": "Nuvio connection is valid.",
        "refresh_token": session.refresh_token,
        "profiles": profiles,
    }

@router.post("/arvio-login")
async def login_arvio(
    body: schemas.ArvioLoginRequest,
    current_user: User = Depends(get_current_user),
):
    from core import arvio

    url = await validate_service_url(body.url, "ARVIO URL")
    try:
        session, profiles = await arvio.authenticate(url, body.email, body.password, api_key=body.app_key)
    except arvio.ArvioAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "url": url,
        "refresh_token": session.refresh_token,
        "profiles": profiles,
    }

@router.post("/test-arvio")
async def test_arvio(
    body: schemas.ArvioConnectionTestRequest,
    current_user: User = Depends(get_current_user),
):
    from core import arvio

    url = await validate_service_url(body.url, "ARVIO URL")
    try:
        session, profiles = await arvio.validate_connection(url, body.token, body.profile_id, api_key=body.app_key)
    except arvio.ArvioAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "status": "ok",
        "message": "ARVIO connection is valid.",
        "refresh_token": session.refresh_token,
        "profiles": profiles,
    }

@router.post("/test-radarr")
async def test_radarr(
    body: schemas.ServiceConnectionTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import radarr
    _prevent_sensitive_response_caching(response)
    url = await validate_service_url(body.url, "Radarr URL")
    success = await radarr.validate_connection(url, body.token.get_secret_value())
    if not success:
        raise HTTPException(status_code=400, detail="Failed to connect to Radarr")
    return {"status": "ok"}

@router.post("/radarr/profiles")
async def get_radarr_profiles(
    body: schemas.ServiceConnectionTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import radarr
    _prevent_sensitive_response_caching(response)
    url = await validate_service_url(body.url, "Radarr URL")
    token = body.token.get_secret_value()
    quality_profiles = await radarr.get_quality_profiles(url, token)
    root_folders = await radarr.get_root_folders(url, token)
    tags = await radarr.get_tags(url, token)
    return {
        "quality_profiles": quality_profiles,
        "root_folders": root_folders,
        "tags": tags
    }

@router.post("/test-sonarr")
async def test_sonarr(
    body: schemas.ServiceConnectionTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import sonarr
    _prevent_sensitive_response_caching(response)
    url = await validate_service_url(body.url, "Sonarr URL")
    success = await sonarr.validate_connection(url, body.token.get_secret_value())
    if not success:
        raise HTTPException(status_code=400, detail="Failed to connect to Sonarr")
    return {"status": "ok"}

@router.get("/connection-status")
async def get_connection_status(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    import asyncio
    from core import radarr as rdr, sonarr as snr

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    user_settings = settings_result.scalar_one_or_none()

    conns_result = await db.execute(
        select(MediaServerConnection).where(MediaServerConnection.user_id == current_user.id)
    )
    media_server_conns = conns_result.scalars().all()

    async def check_radarr():
        if not user_settings or not (user_settings.radarr_url and user_settings.radarr_token):
            return {"configured": False, "connected": False}
        connected = await rdr.validate_connection(user_settings.radarr_url, user_settings.radarr_token)
        if not connected:
            return {"configured": True, "connected": False}
        quality_profiles, root_folders, tags = await asyncio.gather(
            rdr.get_quality_profiles(user_settings.radarr_url, user_settings.radarr_token),
            rdr.get_root_folders(user_settings.radarr_url, user_settings.radarr_token),
            rdr.get_tags(user_settings.radarr_url, user_settings.radarr_token),
        )
        return {"configured": True, "connected": True, "quality_profiles": quality_profiles, "root_folders": root_folders, "tags": tags}

    async def check_sonarr():
        if not user_settings or not (user_settings.sonarr_url and user_settings.sonarr_token):
            return {"configured": False, "connected": False}
        connected = await snr.validate_connection(user_settings.sonarr_url, user_settings.sonarr_token)
        if not connected:
            return {"configured": True, "connected": False}
        quality_profiles, root_folders, tags = await asyncio.gather(
            snr.get_quality_profiles(user_settings.sonarr_url, user_settings.sonarr_token),
            snr.get_root_folders(user_settings.sonarr_url, user_settings.sonarr_token),
            snr.get_tags(user_settings.sonarr_url, user_settings.sonarr_token),
        )
        return {"configured": True, "connected": True, "quality_profiles": quality_profiles, "root_folders": root_folders, "tags": tags}

    async def check_trakt():
        if not user_settings or not (user_settings.trakt_access_token and user_settings.trakt_client_id):
            return {"configured": False, "connected": False}
        try:
            await trakt_auth.ensure_valid_trakt_token(db, user_settings, force_check=True)
            return {"configured": True, "connected": True}
        except trakt_auth.TraktTokenError:
            return {"configured": True, "connected": False}

    async def check_media_server(conn):
        from core import arvio, jellyfin, nuvio, plex, stremio

        if conn.type == 'steam':
            from core.config import settings as runtime_settings
            return {'id': conn.id, 'connected': bool(runtime_settings.steam_web_api_key)}

        try:
            if conn.type == "plex":
                connected = await plex.validate_connection(conn.url, conn.token)
            elif conn.type == "nuvio":
                profile_id = _parse_nuvio_profile_id(conn.server_user_id)
                # Nuvio's refresh token is single-use; the lock keeps this
                # status check from racing another request (e.g. a second
                # open tab) that reads and redeems the same stale token. The
                # lock alone isn't enough though - conn was loaded before
                # acquiring it, so a request that already rotated the token
                # while this one waited would still leave conn.token stale;
                # re-read it now that the lock is held.
                async with nuvio.connection_lock(conn.id):
                    from core.connection_identity import refresh_stream_connection, persist_rotated_session
                    await refresh_stream_connection(db, conn)
                    session, profiles = await nuvio.validate_connection(
                        conn.url, conn.token, profile_id,
                        on_refresh=lambda rotated: persist_rotated_session(db, conn, rotated),
                    )
                conn.server_username = _nuvio_profile_name(profiles, profile_id)
                connected = True
            elif conn.type == "arvio":
                profile_id = conn.server_user_id if (conn.server_user_id and conn.server_user_id != "undefined") else None
                # Same single-use rotating refresh token as Nuvio - see the
                # comment on the Nuvio branch above. Re-read conn under the
                # lock before redeeming its token.
                async with arvio.connection_lock(conn.id):
                    await db.refresh(conn)
                    session, profiles = await arvio.validate_connection(conn.url, conn.token, profile_id)
                    conn.token = session.refresh_token
                if profile_id is None and profiles:
                    conn.server_user_id = profiles[0]["id"]
                    await db.commit()
                conn.server_username = arvio.get_profile_name(profiles, conn.server_user_id)
                connected = True
            elif conn.type == "stremio":
                from core.connection_identity import refresh_stream_connection
                async with stremio.connection_lock(conn.id):
                    await refresh_stream_connection(db, conn)
                    account = await stremio.validate_auth_key(conn.token)
                    conn.server_username = str(account.get("email") or "Stremio")
                connected = True
            else:
                connected = await jellyfin.validate_connection(conn.url, conn.token, conn.server_user_id)
        except Exception:
            connected = False
        result = {"id": conn.id, "connected": connected}
        if conn.type == "nuvio" and connected:
            result["token"] = conn.token
            result["profile_name"] = conn.server_username
            result["profiles"] = [
                {
                    "profile_index": profile.get("profile_index"),
                    "name": str(profile.get("name") or "").strip()
                    or f"Profile {profile.get('profile_index')}",
                }
                for profile in profiles
            ]
        elif conn.type == "arvio" and connected:
            result["token"] = conn.token
            result["profile_name"] = conn.server_username
            result["profiles"] = profiles
        return result

    async def check_simkl():
        from core import simkl as simkl_client
        if not user_settings or not (user_settings.simkl_access_token and user_settings.simkl_client_id):
            return {"configured": False, "connected": False}
        connected = await simkl_client.validate_token(user_settings.simkl_client_id, user_settings.simkl_access_token)
        return {"configured": True, "connected": connected}

    async def check_mdblist():
        from core import mdblist
        if not user_settings or not user_settings.mdblist_api_key:
            return {"configured": False, "connected": False}
        connected = await mdblist.validate_api_key(user_settings.mdblist_api_key)
        return {"configured": True, "connected": connected}

    rdr_status, snr_status, trakt_status, simkl_status, mdblist_status = await asyncio.gather(
        check_radarr(), check_sonarr(), check_trakt(), check_simkl(), check_mdblist(),
    )
    # Cloud-media checks refresh/persist ORM state. Multiple accounts must not
    # issue concurrent operations against this shared AsyncSession.
    ms_statuses = [await check_media_server(conn) for conn in media_server_conns]
    if any(conn.type in ("nuvio", "stremio") for conn in media_server_conns):
        await _commit_stream_connection(db)

    return {"radarr": rdr_status, "sonarr": snr_status, "trakt": trakt_status, "simkl": simkl_status, "mdblist": mdblist_status, "connections": ms_statuses}

@router.post("/sonarr/profiles")
async def get_sonarr_profiles(
    body: schemas.ServiceConnectionTestRequest,
    response: Response,
    current_user: User = Depends(get_current_user)
):
    from core import sonarr
    _prevent_sensitive_response_caching(response)
    url = await validate_service_url(body.url, "Sonarr URL")
    token = body.token.get_secret_value()
    quality_profiles = await sonarr.get_quality_profiles(url, token)
    root_folders = await sonarr.get_root_folders(url, token)
    tags = await sonarr.get_tags(url, token)
    return {
        "quality_profiles": quality_profiles,
        "root_folders": root_folders,
        "tags": tags
    }

