# ruff: noqa
from ._shared import *

async def refresh_tvdb_show_metadata(
    tvdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    api_key = await settings_store.get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    show_result = await db.execute(select(ShowModel).where(ShowModel.tvdb_id == tvdb_id))
    show = show_result.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found in local library")

    try:
        # cache_ttl=None: this is the user explicitly asking for fresh data -
        # see the matching comment on refresh_show_metadata's tmdb.get_show call.
        raw = await tvdb_client.get_series(tvdb_id, api_key, cache_ttl=None)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    metadata_lang = await get_user_metadata_language(db, current_user.id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    if show.tmdb_id:
        tmdb_api_key = await settings_store.get_user_tmdb_key(db, current_user.id)
        if not settings_store.check_tmdb_key(tmdb_api_key):
            raise HTTPException(status_code=400, detail="TMDB API key not configured")
        try:
            mapping = await ensure_episode_order_mapping(
                db,
                show.tmdb_id,
                tmdb_api_key,
                api_key,
                force=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Episode mapping failed: {exc}")
        await db.commit()
        return {
            "message": "Episode mapping refreshed successfully",
            "mapping": mapping,
        }

    show_fmt = tvdb_client.format_series(raw, language=tvdb_lang)
    show.title = show_fmt["title"] or show.title
    show.original_title = show_fmt.get("original_title")
    show.overview = show_fmt.get("overview")
    show.poster_path = show_fmt.get("poster_path")
    show.backdrop_path = show_fmt.get("backdrop_path")
    show.status = show_fmt.get("status")
    show.first_air_date = show_fmt.get("first_air_date")
    show.last_air_date = show_fmt.get("last_air_date")
    show.tmdb_data = {
        **(show.tmdb_data or {}),
        **tvdb_fields(show_fmt, show.tmdb_data),
        "seasons": show_fmt.get("seasons", []),
        "genres": show_fmt.get("genres", []),
        "source": "tvdb",
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.commit()
    from core.season_releases import refresh_season_release_notifications
    await refresh_season_release_notifications(db)
    return {"message": "Metadata refreshed successfully"}
