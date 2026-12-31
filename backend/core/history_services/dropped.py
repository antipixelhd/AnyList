# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

async def _push_show_dropped_to_providers(db: AsyncSession, settings: UserSettings, tmdb_id: int, *, remove: bool) -> None:
    """Best-effort push of a show's dropped state to Trakt/MDBList - never
    raises, mirrors _push_list_item_to_trakt's error-swallowing pattern
    (routers/lists.py) since a failed provider push shouldn't block the local
    drop/undrop action itself."""
    if settings.trakt_push_dropped and settings.trakt_access_token and settings.trakt_client_id:
        try:
            token = await trakt_auth.ensure_valid_trakt_token(db, settings)
            if remove:
                await trakt_client.remove_from_hidden(settings.trakt_client_id, token, "dropped", tmdb_id)
            else:
                await trakt_client.add_to_hidden(settings.trakt_client_id, token, "dropped", tmdb_id)
        except Exception as exc:
            logger.warning("Failed to push dropped show to Trakt (tmdb_id=%s, remove=%s): %s", tmdb_id, remove, exc)

    if settings.mdblist_push_dropped and settings.mdblist_api_key:
        from core import mdblist as mdblist_client
        try:
            if remove:
                await mdblist_client.remove_dropped(settings.mdblist_api_key, tmdb_id)
            else:
                await mdblist_client.push_dropped(settings.mdblist_api_key, tmdb_id, _iso_utc_now())
        except Exception as exc:
            logger.warning("Failed to push dropped show to MDBList (tmdb_id=%s, remove=%s): %s", tmdb_id, remove, exc)

def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

class DropShowRequest(BaseModel):
    show_id: int

@router.post("/drop/show")
async def drop_show(
    body: DropShowRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Drop a show: excluded from Next Up, Calendar, and Discover/
    recommendations, without touching watch history (#117)."""
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not settings:
        raise HTTPException(status_code=404, detail="Settings not found")
    dropped = list(settings.dropped_shows or [])
    if body.show_id not in dropped:
        dropped.append(body.show_id)
        settings.dropped_shows = dropped
        flag_modified(settings, "dropped_shows")
        await db.commit()

    show_result = await db.execute(select(Show).where(Show.id == body.show_id))
    show = show_result.scalar_one_or_none()
    if show and show.tmdb_id:
        await _push_show_dropped_to_providers(db, settings, show.tmdb_id, remove=False)
    return {"status": "ok"}

@router.delete("/drop/show")
async def undrop_show(
    show_id: int = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not settings:
        raise HTTPException(status_code=404, detail="Settings not found")
    dropped = list(settings.dropped_shows or [])
    if show_id in dropped:
        dropped.remove(show_id)
        settings.dropped_shows = dropped
        flag_modified(settings, "dropped_shows")
        await db.commit()

    show_result = await db.execute(select(Show).where(Show.id == show_id))
    show = show_result.scalar_one_or_none()
    if show and show.tmdb_id:
        await _push_show_dropped_to_providers(db, settings, show.tmdb_id, remove=True)
    return {"status": "ok"}

class DropMovieRequest(BaseModel):
    # dropped_movies stores local Media.id. Callers with a local row send it
    # directly; a movie opened straight from TMDB (not watched/collected) has
    # no local row yet, so it sends tmdb_id and we resolve/create one (#330).
    media_id: int | None = None
    tmdb_id: int | None = None

async def _resolve_movie_media_id(
    db: AsyncSession, user_id: int, media_id: int | None, tmdb_id: int | None, *, create: bool
) -> int | None:
    """Turn a (media_id | tmdb_id) drop/undrop request into a local movie
    Media.id. create=True materialises the row from TMDB when it doesn't
    exist yet (drop); create=False just looks (undrop - nothing to remove
    if there's no row)."""
    if media_id and media_id > 0:
        return media_id
    if not tmdb_id:
        return None
    existing = (await db.execute(
        select(Media)
        .where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.movie)
        .order_by(Media.id)
    )).scalars().first()
    if existing:
        return existing.id
    if not create:
        return None
    api_key = await settings_store.get_user_tmdb_key(db, user_id)
    try:
        data = await tmdb.get_movie(tmdb_id, api_key=api_key)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Movie not found on TMDB: {e}")
    media, _created = await create_media_safely(db, tmdb_id, MediaType.movie, title=data.get("title") or "")
    await enrich_media(media, api_key=api_key)
    await db.flush()
    return media.id

@router.post("/drop/movie")
async def drop_movie(
    body: DropMovieRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Drop a movie: excluded from Continue Watching and Discover/
    recommendations, without touching watch history (#117). Neither Trakt
    nor MDBList support a dropped-movie concept, so this is local-only.

    The underlying PlaybackProgress row is left alone rather than deleted -
    get_continue_watching already filters it out by dropped_movies, and
    keeping it means the resume position survives if the movie is later
    undropped, instead of being lost."""
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not settings:
        raise HTTPException(status_code=404, detail="Settings not found")
    media_id = await _resolve_movie_media_id(db, current_user.id, body.media_id, body.tmdb_id, create=True)
    if not media_id:
        raise HTTPException(status_code=400, detail="media_id or tmdb_id is required")
    dropped = list(settings.dropped_movies or [])
    if media_id not in dropped:
        dropped.append(media_id)
        settings.dropped_movies = dropped
        flag_modified(settings, "dropped_movies")
        await db.commit()
    return {"status": "ok"}

@router.delete("/drop/movie")
async def undrop_movie(
    media_id: int | None = Query(None),
    tmdb_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if settings:
        resolved = await _resolve_movie_media_id(db, current_user.id, media_id, tmdb_id, create=False)
        dropped = list(settings.dropped_movies or [])
        if resolved is not None and resolved in dropped:
            dropped.remove(resolved)
            settings.dropped_movies = dropped
            flag_modified(settings, "dropped_movies")
            await db.commit()
    return {"status": "ok"}

@router.get("/dropped")
async def list_dropped(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Every dropped show and movie, for the dedicated Dropped page (#330).

    dropped_shows / dropped_movies store bare local ids with no timestamps;
    they're returned newest-drop-first (drop appends to the list)."""
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    show_ids = list(settings.dropped_shows or []) if settings else []
    movie_ids = list(settings.dropped_movies or []) if settings else []

    shows_out: list[dict] = []
    if show_ids:
        rows = (await db.execute(select(Show).where(Show.id.in_(show_ids)))).scalars().all()
        by_id = {s.id: s for s in rows}
        for sid in reversed(show_ids):
            s = by_id.get(sid)
            if not s:
                continue
            shows_out.append({
                "id": s.id,
                "tmdb_id": s.tmdb_id,
                "tvdb_id": s.tvdb_id,
                "title": s.title,
                "poster_path": s.poster_path,
                "year": (s.first_air_date or "")[:4] or None,
                "status": s.status,
            })

    movies_out: list[dict] = []
    if movie_ids:
        rows = (await db.execute(
            select(Media).where(Media.id.in_(movie_ids), Media.media_type == MediaType.movie)
        )).scalars().all()
        by_id = {m.id: m for m in rows}
        for mid in reversed(movie_ids):
            m = by_id.get(mid)
            if not m:
                continue
            movies_out.append({
                "id": m.id,
                "tmdb_id": m.tmdb_id,
                "title": m.title,
                "poster_path": m.poster_path,
                "year": (m.release_date or "")[:4] or None,
            })

    return {"shows": shows_out, "movies": movies_out}

