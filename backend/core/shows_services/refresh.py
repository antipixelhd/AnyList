# ruff: noqa
from ._shared import *

async def refresh_show_metadata(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    api_key = await settings_store.get_user_tmdb_key(db, current_user.id)
    if not settings_store.check_tmdb_key(api_key):
        raise HTTPException(status_code=400, detail="TMDB API key not configured")

    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found in local library")

    try:
        # cache_ttl=None: this is the user explicitly asking for fresh data -
        # the shared 30-minute TMDB response cache would otherwise silently
        # hand back whatever was last fetched (e.g. from just browsing the
        # show page moments earlier), making "Refresh Metadata" a no-op.
        data = await tmdb.get_show(series_tmdb_id, api_key=api_key, cache_ttl=None)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TMDB fetch failed: {e}")

    show_metadata.apply_show_metadata(show, data)

    # Re-enrich all local episodes linked to this show
    ep_result = await db.execute(
        select(Media)
        .where(Media.media_type == MediaType.episode)
        .where(Media.show_id == show.id)
    )
    episodes = ep_result.scalars().all()

    # Also find orphaned episodes (show_id = null) in this user's collection
    # whose (season_number, episode_number) match TMDB data for this show.
    # This happens when the show's TMDB lookup failed during the original sync,
    # leaving episodes with no show_id even though they belong to this show.
    user_media_ids_sq = select(Collection.media_id).where(Collection.user_id == current_user.id)
    orphan_result = await db.execute(
        select(Media)
        .where(
            Media.media_type == MediaType.episode,
            Media.show_id.is_(None),
            Media.id.in_(user_media_ids_sq),
        )
    )
    orphans = orphan_result.scalars().all()

    semaphore = asyncio.Semaphore(10)
    season_data: dict[int, dict[int, dict]] = {}

    # Collect seasons needed: linked episodes + all show seasons (for orphan matching)
    linked_seasons = {ep.season_number for ep in episodes if ep.season_number is not None}
    tmdb_seasons = {s["season_number"] for s in data.get("seasons", [])}
    orphan_seasons = {ep.season_number for ep in orphans if ep.season_number is not None}
    # Only fetch seasons that could contain orphans belonging to this show
    needed_seasons = linked_seasons | (tmdb_seasons & orphan_seasons)

    async def fetch_season(sn: int) -> None:
        async with semaphore:
            try:
                # See the matching comment on the tmdb.get_show call above.
                d = await tmdb.get_season(series_tmdb_id, sn, api_key=api_key, cache_ttl=None)
                season_data[sn] = {ep["episode_number"]: ep for ep in d.get("episodes", [])}
            except Exception:
                season_data[sn] = {}

    # Some shows have season/episode numbering that only lines up under TVDB,
    # not TMDB (#162, #186) - episodes this refresh can't find in season_data
    # fall back to the show's TVDB match, when it has one, instead of being
    # silently left with stale/incomplete metadata.
    tvdb_api_key = None
    tvdb_lang = None
    tvdb_season_data: dict[int, dict[int, dict]] = {}
    if show.tvdb_id:
        tvdb_api_key = await settings_store.get_user_tvdb_key(db, current_user.id)
        if tvdb_api_key:
            tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))

    async def fetch_tvdb_season(sn: int) -> None:
        async with semaphore:
            try:
                # See the matching comment on the tmdb.get_show call above.
                raw_eps = await tvdb_client.get_series_episodes(
                    show.tvdb_id, sn, tvdb_api_key, language=tvdb_lang, cache_ttl=None,
                )
                tvdb_season_data[sn] = {e.get("number"): e for e in raw_eps}
            except Exception:
                tvdb_season_data[sn] = {}

    if needed_seasons:
        fetches = [fetch_season(sn) for sn in needed_seasons]
        if tvdb_api_key:
            fetches += [fetch_tvdb_season(sn) for sn in needed_seasons]
        await asyncio.gather(*fetches)

    def apply_episode_data(media: Media, ep: dict) -> None:
        media.show_id = show.id
        media.tmdb_id = ep.get("id") or media.tmdb_id
        media.title = ep.get("name") or media.title
        media.overview = ep.get("overview")
        media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
        media.release_date = ep.get("air_date")
        media.tmdb_rating = ep.get("vote_average")
        media.runtime = ep.get("runtime") or media.runtime  # see #169
        media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}

    async def apply_tvdb_episode_data(media: Media, raw_ep: dict) -> None:
        media.show_id = show.id
        await enrich_episode_from_tvdb(media, tvdb_client.format_episode(raw_ep))

    async def apply_best_available(media: Media) -> Media:
        if media.season_number is None:
            return media
        ep = season_data.get(media.season_number, {}).get(media.episode_number)
        if ep:
            return await apply_media_change_safely(
                db, media, lambda media=media, ep=ep: apply_episode_data(media, ep)
            )
        # media.season_number/episode_number are only safe to reuse as TVDB
        # query keys when they're already confirmed TVDB-native (this row was
        # created via the TVDB fallback before). For an episode that was
        # successfully enriched from TMDB, these numbers are TMDB-canonical -
        # a TEMPORARY TMDB failure for its season this run (unrelated to real
        # TVDB/TMDB divergence) would otherwise silently overwrite it with a
        # DIFFERENT, wrong TVDB episode's data instead of just leaving it
        # untouched (see #186 follow-up - this is the same mistake as
        # get_episode_detail's, but persisted instead of just displayed).
        if is_unmapped_tvdb_episode(media):
            tvdb_ep = tvdb_season_data.get(media.season_number, {}).get(media.episode_number)
            if tvdb_ep:
                return await apply_media_change_safely(
                    db, media, lambda media=media, tvdb_ep=tvdb_ep: apply_tvdb_episode_data(media, tvdb_ep)
                )
        return media

    episode_ids: list[int] = []
    for media in episodes:
        media = await apply_best_available(media)
        episode_ids.append(media.id)

    # Adopt orphans whose (season, episode) has exactly one candidate in this show's TMDB/TVDB data
    orphan_ids: list[int] = []
    for media in orphans:
        if media.episode_number is not None:
            media = await apply_best_available(media)
        orphan_ids.append(media.id)

    all_media_ids = episode_ids + orphan_ids
    await media_presentation.refresh_technical_data(db, all_media_ids, current_user.id)

    await db.commit()
    from core.season_releases import refresh_season_release_notifications
    await refresh_season_release_notifications(db)
    return {"message": "Metadata refreshed successfully"}

async def _load_tvdb_show(tvdb_id: int, db: AsyncSession, current_user: User | None):
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await settings_store.get_user_tvdb_key(db, effective_user_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw = await tvdb_client.get_series(tvdb_id, api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")
    return raw, api_key, metadata_lang, tvdb_lang, effective_user_id
