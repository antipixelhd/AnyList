# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.get("/request-status")
async def get_request_status(
    tmdb_id: int = Query(...),
    media_type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Check whether a movie/series is already monitored in Radarr/Sonarr."""
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_q.scalar_one_or_none()
    gs = await settings_store.get_global_settings(db)

    monitored = False

    try:
        if media_type == MediaType.movie:
            radarr_cfg = arr_settings._effective_radarr(settings, gs)
            if not radarr_cfg:
                raise HTTPException(status_code=503, detail="Radarr not configured")
            url = radarr_cfg.radarr_url.rstrip("/")
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(
                    f"{url}/api/v3/movie/lookup",
                    params={"apiKey": radarr_cfg.radarr_token, "term": f"tmdb:{tmdb_id}"},
                )
                if res.status_code == 200:
                    for entry in res.json():
                        if entry.get("id"):
                            monitored = True
                            break

        elif media_type == MediaType.series:
            sonarr_cfg = arr_settings._effective_sonarr(settings, gs)
            if not sonarr_cfg:
                raise HTTPException(status_code=503, detail="Sonarr not configured")
            tvdb_id: int | None = None
            show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == tmdb_id))
            show_row = show_q.scalar_one_or_none()
            if show_row and show_row.tmdb_data:
                tvdb_id = (show_row.tmdb_data.get("external_ids") or {}).get("tvdb_id")
            if not tvdb_id:
                from core import tmdb as tmdb_core
                tmdb_key = await settings_store.get_user_tmdb_key(db, current_user.id)
                ext_ids = await tmdb_core.get_external_ids(tmdb_id, "tv", api_key=tmdb_key)
                tvdb_id = ext_ids.get("tvdb_id")
            if tvdb_id:
                url = sonarr_cfg.sonarr_url.rstrip("/")
                async with httpx.AsyncClient(timeout=5.0) as client:
                    res = await client.get(
                        f"{url}/api/v3/series/lookup",
                        params={"apiKey": sonarr_cfg.sonarr_token, "term": f"tvdb:{tvdb_id}"},
                    )
                    if res.status_code == 200:
                        for entry in res.json():
                            if entry.get("id"):
                                monitored = True
                                break

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Service unavailable")

    return {"monitored": monitored}

@router.get("/{type}/customize-options")
async def get_customize_options(
    type: MediaType,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(require_admin),
):
    """Live root folders/quality profiles/tags for the customize-on-add
    popup, plus the connection's current defaults to pre-select. Admin-only,
    same as the popup itself - resolves the effective Radarr/Sonarr config
    server-side so the token never reaches the client."""
    settings_q = await db.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings = settings_q.scalar_one_or_none()
    gs = await settings_store.get_global_settings(db)

    if type == MediaType.movie:
        radarr_cfg = arr_settings._effective_radarr(settings, gs)
        if not radarr_cfg:
            raise HTTPException(status_code=400, detail="Radarr not configured in settings")
        from core import radarr
        root_folders, quality_profiles, tags = await asyncio.gather(
            radarr.get_root_folders(radarr_cfg.radarr_url, radarr_cfg.radarr_token),
            radarr.get_quality_profiles(radarr_cfg.radarr_url, radarr_cfg.radarr_token),
            radarr.get_tags(radarr_cfg.radarr_url, radarr_cfg.radarr_token),
        )
        return {
            "root_folders": root_folders,
            "quality_profiles": quality_profiles,
            "tags": tags,
            "current": {
                "root_folder": radarr_cfg.radarr_root_folder,
                "quality_profile": radarr_cfg.radarr_quality_profile,
                "tags": radarr_cfg.radarr_tags or [],
            },
        }

    elif type == MediaType.series:
        sonarr_cfg = arr_settings._effective_sonarr(settings, gs)
        if not sonarr_cfg:
            raise HTTPException(status_code=400, detail="Sonarr not configured in settings")
        from core import sonarr
        root_folders, quality_profiles, tags = await asyncio.gather(
            sonarr.get_root_folders(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token),
            sonarr.get_quality_profiles(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token),
            sonarr.get_tags(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token),
        )
        return {
            "root_folders": root_folders,
            "quality_profiles": quality_profiles,
            "tags": tags,
            "current": {
                "root_folder": sonarr_cfg.sonarr_root_folder,
                "quality_profile": sonarr_cfg.sonarr_quality_profile,
                "tags": sonarr_cfg.sonarr_tags or [],
                "season_folder": sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True,
            },
        }

    else:
        raise HTTPException(status_code=400, detail="Can only fetch options for movies or series")

class RequestOverrides(BaseModel):
    """Per-item root folder/quality profile/tags/season-folder override for
    an admin-initiated add - see radarr_customize_on_add/sonarr_customize_on_add.
    Only ever honored for admins (checked server-side below), regardless of
    what a client sends - the *_customize_on_add flags just control whether
    the frontend ever shows the picker that produces this body."""
    root_folder: str | None = None
    quality_profile: int | None = None
    tags: list[int] | None = None
    season_folder: bool | None = None

def _resolve_add_overrides(overrides: RequestOverrides | None, is_admin: bool) -> RequestOverrides | None:
    """Only an admin's own overrides are ever honored - a non-admin client
    sending this body just gets ignored, same as if it sent nothing. Pulled
    out as its own function so this rule is unit-testable without a full
    request/DB round-trip."""
    return overrides if (overrides and is_admin) else None

@router.post("/{type}/{tmdb_id}/request")
async def request_media(
    type: MediaType,
    tmdb_id: int,
    overrides: RequestOverrides | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Request a movie (Radarr) or series (Sonarr)."""
    settings_q = await db.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings = settings_q.scalar_one_or_none()
    gs = await settings_store.get_global_settings(db)

    async def _upsert_request(media_type_str: str, title: str, poster_path: str | None) -> dict:
        """Create or update a pending media request, return 202 response."""
        existing_q = await db.execute(
            select(MediaRequest).where(
                MediaRequest.user_id == current_user.id,
                MediaRequest.tmdb_id == tmdb_id,
                MediaRequest.media_type == media_type_str,
            )
        )
        existing = existing_q.scalar_one_or_none()
        if existing:
            if existing.status == RequestStatus.approved:
                raise HTTPException(status_code=409, detail="Already approved and added")
            existing.status = RequestStatus.pending
            existing.updated_at = func.now()
        else:
            db.add(MediaRequest(
                user_id=current_user.id,
                tmdb_id=tmdb_id,
                media_type=media_type_str,
                title=title,
                poster_path=poster_path,
                status=RequestStatus.pending,
            ))
        await db.commit()
        return {"status": "pending_approval", "message": "Request submitted for admin approval"}

    if type == MediaType.movie:
        radarr_cfg = arr_settings._effective_radarr(settings, gs)
        if not radarr_cfg:
            raise HTTPException(status_code=400, detail="Radarr not configured in settings")

        uses_global = gs and radarr_cfg is gs and not current_user.is_admin
        if uses_global and gs.radarr_require_approval:
            tmdb_key = await settings_store.get_user_tmdb_key(db, current_user.id)
            try:
                from core import tmdb as tmdb_core
                movie_data = await tmdb_core.get_movie(tmdb_id, api_key=tmdb_key)
                title = (movie_data.get("title") or "").strip()
                poster = tmdb_core.poster_url(movie_data.get("poster_path")) if movie_data.get("poster_path") else None
            except Exception as exc:
                raise HTTPException(status_code=502, detail="Failed to fetch movie metadata from TMDB") from exc
            if not title:
                raise HTTPException(status_code=502, detail="TMDB returned no title for requested movie")
            return await _upsert_request("movie", title, poster)

        ov = _resolve_add_overrides(overrides, current_user.is_admin)

        from core import radarr
        try:
            res = await radarr.add_movie(
                url=radarr_cfg.radarr_url,
                token=radarr_cfg.radarr_token,
                tmdb_id=tmdb_id,
                title="",
                root_folder=(ov.root_folder if ov and ov.root_folder is not None else radarr_cfg.radarr_root_folder),
                quality_profile_id=(ov.quality_profile if ov and ov.quality_profile is not None else radarr_cfg.radarr_quality_profile),
                tags=(ov.tags if ov and ov.tags is not None else radarr_cfg.radarr_tags),
            )
            return res
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Radarr error: {e}")

    elif type == MediaType.series:
        sonarr_cfg = arr_settings._effective_sonarr(settings, gs)
        if not sonarr_cfg:
            raise HTTPException(status_code=400, detail="Sonarr not configured in settings")

        uses_global = gs and sonarr_cfg is gs and not current_user.is_admin
        if uses_global and gs.sonarr_require_approval:
            tmdb_key = await settings_store.get_user_tmdb_key(db, current_user.id)
            try:
                from core import tmdb as tmdb_core
                show_data = await tmdb_core.get_show(tmdb_id, api_key=tmdb_key)
                title = (show_data.get("name") or "").strip()
                poster = tmdb_core.poster_url(show_data.get("poster_path")) if show_data.get("poster_path") else None
            except Exception as exc:
                raise HTTPException(status_code=502, detail="Failed to fetch series metadata from TMDB") from exc
            if not title:
                raise HTTPException(status_code=502, detail="TMDB returned no title for requested series")
            return await _upsert_request("series", title, poster)

        ov = _resolve_add_overrides(overrides, current_user.is_admin)

        from core import sonarr, tmdb
        try:
            tmdb_key = await settings_store.get_user_tmdb_key(db, current_user.id)
            ext_ids = await tmdb.get_external_ids(tmdb_id, "tv", api_key=tmdb_key)
            tvdb_id = ext_ids.get("tvdb_id")

            if not tvdb_id:
                raise HTTPException(status_code=400, detail="Could not find TVDB ID for this show")

            default_season_folder = sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True
            res = await sonarr.add_series(
                url=sonarr_cfg.sonarr_url,
                token=sonarr_cfg.sonarr_token,
                tvdb_id=tvdb_id,
                root_folder=(ov.root_folder if ov and ov.root_folder is not None else sonarr_cfg.sonarr_root_folder),
                quality_profile_id=(ov.quality_profile if ov and ov.quality_profile is not None else sonarr_cfg.sonarr_quality_profile),
                tags=(ov.tags if ov and ov.tags is not None else sonarr_cfg.sonarr_tags),
                season_folder=(ov.season_folder if ov and ov.season_folder is not None else default_season_folder),
            )
            return res
        except Exception as e:
            if isinstance(e, HTTPException): raise e
            raise HTTPException(status_code=500, detail=f"Sonarr error: {e}")

    else:
        raise HTTPException(status_code=400, detail="Can only request movies or series")

@router.post("/movie/{tmdb_id}/refresh")
async def refresh_movie_metadata(
    tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Re-fetch TMDB metadata for a movie the user has in their library."""
    from core.enrichment import enrich_media

    result = await db.execute(
        select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.movie)
    )
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Movie not found")

    coll_result = await db.execute(
        select(Collection).where(Collection.user_id == current_user.id, Collection.media_id == media.id)
    )
    if not coll_result.scalar_one_or_none():
        raise HTTPException(status_code=403, detail="Movie not in your library")

    tmdb_key = await settings_store.get_user_tmdb_key(db, current_user.id)
    # bypass_cache: this is the user explicitly asking for fresh data - see
    # the matching comment on enrich_media's bypass_cache parameter.
    await enrich_media(media, api_key=tmdb_key, bypass_cache=True)

    await media_presentation.refresh_technical_data(db, [media.id], current_user.id)

    await db.commit()
    return {"message": "Metadata refreshed successfully"}

