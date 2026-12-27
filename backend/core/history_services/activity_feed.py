# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

def _effective_runtime(media: Media) -> int | None:
    """Media.runtime, falling back to the cached tmdb_data.runtime for rows
    enriched before #169 populated the column - a NULL there freezes the
    Now Playing bar's live progress (#383). The migration backfills existing
    rows; this covers anything that still slips through."""
    if media.runtime:
        return media.runtime
    raw = (media.tmdb_data or {}).get("runtime")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None

def format_event(event: WatchEvent | PlaybackProgress, media: Media) -> dict:
    # PlaybackProgress has no watched_at; its updated_at remains the display timestamp.
    # A WatchEvent's watched_at may be None (unknown watch date) — preserve that as-is.
    watched_at = event.watched_at if isinstance(event, WatchEvent) else event.updated_at

    data = {
        "id": event.id,
        "media": {
            "id": media.id,
            "tmdb_id": media.tmdb_id, "tvdb_id": media.tvdb_id, "imdb_id": media.imdb_id,
            "type": media.media_type,
            "title": media.title,
            "overview": media.overview,
            "poster_path": media.poster_path,
            "backdrop_path": media.backdrop_path,
            "release_date": media.release_date,
            "tmdb_rating": media.tmdb_rating,
            "user_rating": (media.tmdb_data or {}).get("user_rating"), # Placeholder, will be enriched
            "season_number": media.season_number,
            "episode_number": media.episode_number,
            "runtime": _effective_runtime(media),
            "tagline": media.tagline,
            "genres": (media.tmdb_data or {}).get("genres", []),
            "tvdb_sourced": is_unmapped_tvdb_episode(media),
        },
        "user_id": event.user_id,
        "watched_at": watched_at.isoformat() if watched_at else None,
        "progress_seconds": event.progress_seconds,
        "progress_percent": event.progress_percent,
        "completed": getattr(event, "completed", False),
        "play_count": getattr(event, "play_count", 1),
    }

    if media.media_type == MediaType.episode and media.show:
        data["media"]["show_title"] = media.show.title
        data["media"]["show_poster_path"] = media.show.poster_path
        data["media"]["show_tmdb_id"] = media.show.tmdb_id
        data["media"]["show_tvdb_id"] = media.show.tvdb_id

    return data

@router.get("")
async def get_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    type: str | None = Query(None),
    q: str | None = Query(None),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    offset = (page - 1) * page_size

    # Watch history is movie/episode only. A watched show or season is a
    # derived state (all of its episodes watched), never a watch event of its
    # own - so a series-level row is always junk from an older buggy import
    # path. Constrain every history query to the two real types so those rows
    # can't surface (they previously leaked into the unfiltered "All" tab and
    # then 404'd trying to open as a movie). See #358.
    type_filter = [type] if type in ("movie", "episode") else ["movie", "episode"]

    # A show's title lives on Show, not on its episode Media rows (those only
    # carry the episode's own title) - so a search for the show name has to
    # reach through the same outer join enrich_with_state/format_event already
    # rely on downstream, not just Media.title.
    search_term = q.strip() if q else None

    base_query = (
        select(func.count())
        .select_from(WatchEvent)
        .join(Media, Media.id == WatchEvent.media_id)
        .outerjoin(Show, Show.id == Media.show_id)
        .where(WatchEvent.user_id == current_user.id)
        .where(WatchEvent.completed == True)
        .where(Media.media_type.in_(type_filter))
    )
    if search_term:
        base_query = base_query.where(
            or_(Media.title.ilike(f"%{search_term}%"), Show.title.ilike(f"%{search_term}%"))
        )

    total_result = await db.execute(base_query)
    total_count = total_result.scalar_one()
    total_pages = max(1, (total_count + page_size - 1) // page_size)

    query = (
        select(WatchEvent, Media)
        .join(Media, Media.id == WatchEvent.media_id)
        .outerjoin(Show, Show.id == Media.show_id)
        .options(selectinload(WatchEvent.media).selectinload(Media.show))
        .where(WatchEvent.user_id == current_user.id)
        .where(WatchEvent.completed == True)
        .where(Media.media_type.in_(type_filter))
        .order_by(WatchEvent.watched_at.desc().nulls_last(), WatchEvent.id.desc())
    )
    if search_term:
        query = query.where(
            or_(Media.title.ilike(f"%{search_term}%"), Show.title.ilike(f"%{search_term}%"))
        )

    query = query.offset(offset).limit(page_size)

    result = await db.execute(query)
    rows = result.all()

    events = [format_event(e, m) for e, m in rows]
    if events:
        await media_presentation.enrich_with_state(db, current_user.id, [e["media"] for e in events])
        lang = await get_user_metadata_language(db, current_user.id)
        if lang:
            media_ids = [e["media"]["id"] for e in events if e["media"].get("id")]
            translations = await get_media_translations(db, media_ids, lang)
            for event in events:
                t = translations.get(event["media"].get("id"))
                if t:
                    m = event["media"]
                    if t.get("title"): m["title"] = t["title"]
                    if t.get("overview"): m["overview"] = t["overview"]
                    if t.get("poster_path"): m["poster_path"] = t["poster_path"]

    return {
        "page": page,
        "page_size": page_size,
        "total_results": total_count,
        "total_pages": total_pages,
        "results": events,
    }

@router.get("/now-playing")
async def get_now_playing(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Active playback sessions for the current user."""
    result = await db.execute(
        select(PlaybackSession, Media, Show)
        .join(Media, Media.id == PlaybackSession.media_id)
        .outerjoin(Show, Show.id == Media.show_id)
        .where(PlaybackSession.user_id == current_user.id)
        .order_by(desc(PlaybackSession.updated_at))
    )
    rows = result.all()
    sessions = []
    # media_id -> show_id, for the translation overlay below - not itself part
    # of the response, just tracked alongside the loop that already knows it.
    show_id_by_media_id: dict[int, int] = {}
    for session, media, show in rows:
        item: dict = {
            "session_key": session.session_key,
            "source": session.source,
            "state": session.state,
            "progress_percent": session.progress_percent,
            "progress_seconds": session.progress_seconds,
            "started_at": session.started_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "media": {
                "id": media.id,
                "tmdb_id": media.tmdb_id, "tvdb_id": media.tvdb_id, "imdb_id": media.imdb_id,
                "type": media.media_type,
                "title": media.title,
                "poster_path": media.poster_path,
                "backdrop_path": media.backdrop_path,
                "season_number": media.season_number,
                "episode_number": media.episode_number,
                "runtime": _effective_runtime(media),
                "tvdb_sourced": is_unmapped_tvdb_episode(media),
                "has_mid_credits_scene": (media.tmdb_data or {}).get("has_mid_credits_scene", False),
                "has_post_credits_scene": (media.tmdb_data or {}).get("has_post_credits_scene", False),
            },
        }
        if media.media_type == MediaType.episode and show:
            item["media"]["show_title"] = show.title
            item["media"]["show_tmdb_id"] = show.tmdb_id
            item["media"]["show_tvdb_id"] = show.tvdb_id
            item["media"]["show_poster_path"] = show.poster_path
            item["media"]["show_backdrop_path"] = show.backdrop_path
            show_id_by_media_id[media.id] = show.id
        elif media.media_type == MediaType.episode and not media.show_id:
            hint = (media.tmdb_data or {}).get("show_title")
            if hint:
                item["media"]["show_title"] = hint
        sessions.append(item)

    # Apply the viewer's metadata language (#404 follow-up) - this endpoint
    # builds its own dicts inline rather than going through the usual
    # enrich_with_state + translation pass every other listing gets, so the
    # Now Playing bar showed untranslated titles/names regardless of the
    # user's setting. Movies/episodes translate via MediaTranslation on their
    # own media id; the show name shown alongside an episode translates via
    # ShowTranslation on the Show row instead (same split as Next Up/lists).
    if sessions:
        lang = await get_user_metadata_language(db, current_user.id)
        if lang:
            media_list = [s["media"] for s in sessions]
            media_ids = [m["id"] for m in media_list if m.get("id")]
            translations = await get_media_translations(db, media_ids, lang)
            apply_translations(media_list, translations)

            show_ids = set(show_id_by_media_id.values())
            if show_ids:
                show_translations = await get_show_translations(db, list(show_ids), lang)
                for m in media_list:
                    t = show_translations.get(show_id_by_media_id.get(m.get("id")))
                    if t and t.get("title") and m.get("show_title"):
                        m["show_title"] = t["title"]

    # Episode-order preference / TVDB position translation (#186) - this
    # endpoint builds its own dict inline rather than going through
    # enrich_with_state, so it needs the same batched lookups + attach step
    # done separately, in a second pass now that every session's show_tmdb_id
    # is known. Session counts here are always small (active playback only),
    # so a second pass over `sessions` costs nothing.
    series_ids = {
        s["media"]["show_tmdb_id"] for s in sessions if s["media"].get("show_tmdb_id")
    }
    if series_ids:
        order_keys = await get_order_keys_for_series(db, current_user.id, list(series_ids))
        order_positions: dict[tuple[int, int, int], object] = {}
        if order_keys:
            by_pair = await get_positions_for_series(
                db, [(sid, key) for sid, key in order_keys.items()]
            )
            for (sid, _key), canon_map in by_pair.items():
                for (cs, ce), pos in canon_map.items():
                    order_positions[(sid, cs, ce)] = pos
        for s in sessions:
            media_presentation._attach_episode_order_fields(s["media"], order_keys, order_positions)

    return {"now_playing": sessions}

@router.delete("/sessions")
async def clear_now_playing_sessions(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Delete all active playback sessions for the current user."""
    await db.execute(
        delete(PlaybackSession).where(PlaybackSession.user_id == current_user.id)
    )
    await db.commit()
    return {"status": "ok"}

@router.get("/rate-prompt")
async def rate_prompt(
    media_id: int = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Should the homepage show a "rate this" popup for a just-finished item? (#177)

    Called by the Now Playing poller when a session disappears from the bar.
    Returns should_prompt=True only when the user opted in for this media type,
    a completed WatchEvent for it landed within RATE_PROMPT_WINDOW, and they
    have not already rated it. The media block feeds the popup's poster/title.
    """
    none_response = {"should_prompt": False, "media": None}

    media = (await db.execute(
        select(Media).options(selectinload(Media.show)).where(Media.id == media_id)
    )).scalar_one_or_none()
    if media is None or not media.tmdb_id or is_unmapped_tvdb_episode(media):
        return none_response

    settings_row = (await db.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )).scalar_one_or_none()
    if media.media_type == MediaType.movie:
        opted_in = bool(settings_row and settings_row.rate_prompt_movies)
    elif media.media_type == MediaType.episode:
        opted_in = bool(settings_row and settings_row.rate_prompt_episodes)
    else:
        opted_in = False
    if not opted_in:
        return none_response

    recent_completion = (await db.execute(
        select(WatchEvent.id).where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.media_id == media_id,
            WatchEvent.completed == True,
            WatchEvent.watched_at >= datetime.utcnow() - RATE_PROMPT_WINDOW,
        ).limit(1)
    )).scalar_one_or_none()
    if recent_completion is None:
        return none_response

    # Movie and episode ratings are both stored with season_number NULL
    # (submit_rating collapses an episode's season to None), so one check covers both.
    already_rated = (await db.execute(
        select(Rating.id).where(
            Rating.media_id == media_id,
            Rating.user_id == current_user.id,
            Rating.season_number.is_(None),
        ).limit(1)
    )).scalar_one_or_none()
    if already_rated is not None:
        return none_response

    show = media.show if media.media_type == MediaType.episode else None
    # Episodes: the still (media.poster_path) shown landscape in the popup, show
    # poster as the fallback. Movies: their own poster.
    poster = media.poster_path or (show.poster_path if show else None)
    return {
        "should_prompt": True,
        "media": {
            "id": media.id,
            "tmdb_id": media.tmdb_id, "tvdb_id": media.tvdb_id, "imdb_id": media.imdb_id,
            "type": media.media_type.value,
            "title": media.title,
            "show_title": show.title if show else None,
            "season_number": media.season_number,
            "episode_number": media.episode_number,
            "poster_path": poster,
        },
    }

@router.get("/continue-watching")
async def get_continue_watching(
    limit: int | None = Query(20),
    include_hidden: bool = Query(False),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Items currently in progress."""
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    dropped_movie_ids = set(settings.dropped_movies or []) if settings else set()

    filters = [PlaybackProgress.user_id == current_user.id]
    if dropped_movie_ids and not include_hidden:
        filters.append(Media.id.notin_(dropped_movie_ids))
    query = (
        select(PlaybackProgress, Media)
        .join(Media, Media.id == PlaybackProgress.media_id)
        .options(selectinload(PlaybackProgress.media).selectinload(Media.show))
        .where(*filters)
        .order_by(desc(PlaybackProgress.updated_at))
    )
    if limit is not None:
        query = query.limit(limit)
    result = await db.execute(query)
    rows = result.all()
    items = [format_event(e, m) for e, m in rows]
    for item in items:
        # Only ever true for movies - episodes have no drop concept.
        item["media"]["dropped"] = item["media"]["id"] in dropped_movie_ids
    if items:
        await media_presentation.enrich_with_state(db, current_user.id, [i["media"] for i in items])
        lang = await get_user_metadata_language(db, current_user.id)
        if lang:
            media_ids = [i["media"]["id"] for i in items if i["media"].get("id")]
            translations = await get_media_translations(db, media_ids, lang)
            for item in items:
                t = translations.get(item["media"].get("id"))
                if t:
                    m = item["media"]
                    if t.get("title"): m["title"] = t["title"]
                    if t.get("overview"): m["overview"] = t["overview"]
                    if t.get("poster_path"): m["poster_path"] = t["poster_path"]
    return {"continue_watching": items}

@router.delete("/continue-watching")
async def dismiss_continue_watching(
    media_id: int = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Remove a single item from the continue-watching list."""
    await db.execute(
        delete(PlaybackProgress).where(
            PlaybackProgress.user_id == current_user.id,
            PlaybackProgress.media_id == media_id,
        )
    )
    await db.commit()
    return {"status": "ok"}

