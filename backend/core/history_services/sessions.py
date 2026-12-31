# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

async def _get_or_create_media_for_session(
    db: AsyncSession,
    body: schemas.ManualSessionStart,
    user_id: int,
) -> Media:
    # Prefer direct media_id lookup (used for TVDB-only episodes with no tmdb_id)
    if body.media_id:
        result = await db.execute(select(Media).where(Media.id == body.media_id))
        media = result.scalar_one_or_none()
        if media:
            return media

    if body.tmdb_id:
        result = await db.execute(
            select(Media)
            .where(Media.tmdb_id == body.tmdb_id, Media.media_type == body.media_type)
            .order_by(Media.id)
        )
        media = result.scalars().first()
        if media:
            return media

    api_key = await settings_store.get_user_tmdb_key(db, user_id)

    if body.media_type == MediaType.movie:
        if not body.tmdb_id:
            raise HTTPException(status_code=400, detail="tmdb_id required for movies")
        if not settings_store.check_tmdb_key(api_key):
            raise HTTPException(status_code=404, detail="Movie not in library and TMDB key not configured")
        try:
            data = await tmdb.get_movie(body.tmdb_id, api_key=api_key)
            title = data.get("title") or body.title or "Unknown"
        except Exception:
            title = body.title or "Unknown"
        media, _created = await create_media_safely(db, body.tmdb_id, body.media_type, title=title)
        try:
            await enrich_media(media, api_key=api_key)
        except Exception:
            pass
    else:
        # Episode: create a minimal row from request data. If the show isn't
        # in the local DB yet - e.g. starting a manual session from an
        # episode page for a show never added to Scrob before - resolve or
        # create it now instead of only ever looking one up. Without this,
        # the episode's Media row ends up with no show_id, and the Now
        # Playing bar (which sources an episode's title/poster/link from its
        # linked Show) shows a blank poster, the bare episode title, and no
        # link at all (#366 - same root cause class as #192's webhook
        # fast-path gap, just on the manual-session path instead).
        show = None
        if body.show_tmdb_id:
            show_q = await db.execute(select(Show).where(Show.tmdb_id == body.show_tmdb_id))
            show = show_q.scalar_one_or_none()
            if not show and settings_store.check_tmdb_key(api_key):
                try:
                    show = await show_metadata.find_or_create_show(db, body.show_tmdb_id, api_key)
                except Exception:
                    show = None
        media, _created = await create_media_safely(
            db,
            body.tmdb_id,
            body.media_type,
            title=body.title or "Unknown",
            runtime=body.runtime,
            season_number=body.season_number,
            episode_number=body.episode_number,
            show_id=show.id if show else None,
        )
        if show is not None and media.show_id is None:
            media.show_id = show.id

    return media

@router.post("/session/start")
async def start_manual_session(
    body: schemas.ManualSessionStart,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Start a manual scrobble session for any movie or episode."""
    # A session completes into a watch event, which is movie/episode only - a
    # series-type session would produce a bogus series-level watch event. #358.
    if body.media_type not in (MediaType.movie, MediaType.episode):
        raise HTTPException(status_code=422, detail="media_type must be 'movie' or 'episode'")

    media = await _get_or_create_media_for_session(db, body, current_user.id)

    if media.runtime is None and body.runtime:
        media.runtime = body.runtime

    session_key = f"manual-{current_user.id}-{media.id}"

    await db.execute(delete(PlaybackSession).where(PlaybackSession.session_key == session_key, PlaybackSession.user_id == current_user.id))
    session = PlaybackSession(
        user_id=current_user.id,
        media_id=media.id,
        session_key=session_key,
        source="manual",
        state="playing",
        progress_seconds=0,
        progress_percent=0.0,
    )
    db.add(session)
    await db.commit()

    return {"session_key": session_key, "media_id": media.id, "runtime": media.runtime}

@router.patch("/session/{session_key}")
async def update_manual_session(
    session_key: str,
    body: schemas.ManualSessionUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Heartbeat / pause / resume for a manual session."""
    result = await db.execute(
        select(PlaybackSession).where(
            PlaybackSession.session_key == session_key,
            PlaybackSession.user_id == current_user.id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    media_q = await db.execute(select(Media).where(Media.id == session.media_id))
    media = media_q.scalar_one_or_none()

    runtime_seconds = (media.runtime * 60) if (media and media.runtime) else 0
    progress_pct = (body.progress_seconds / runtime_seconds) if runtime_seconds > 0 else 0.0
    progress_pct = min(1.0, max(0.0, progress_pct))

    session.progress_seconds = body.progress_seconds
    session.progress_percent = progress_pct
    if body.state in ("playing", "paused"):
        session.state = body.state
    session.updated_at = datetime.utcnow()

    if 0.05 <= progress_pct < 0.90:
        prog_q = await db.execute(
            select(PlaybackProgress).where(
                PlaybackProgress.user_id == current_user.id,
                PlaybackProgress.media_id == session.media_id,
            )
        )
        prog = prog_q.scalar_one_or_none()
        if prog:
            prog.progress_seconds = body.progress_seconds
            prog.progress_percent = progress_pct
        else:
            db.add(PlaybackProgress(
                user_id=current_user.id,
                media_id=session.media_id,
                progress_seconds=body.progress_seconds,
                progress_percent=progress_pct,
            ))

    await db.commit()
    return {"status": "ok"}

@router.delete("/session/{session_key}")
async def dismiss_session(
    session_key: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Discard a single Now Playing session without marking it as watched.

    Not source-restricted - originally added for manual sessions, but also
    used by the Now Playing bar's per-item dismiss button (#382) to drop a
    stray webhook-sourced session (e.g. a Plex client that never sent
    media.stop on a Fire TV autoplay transition) without clearing every
    other active session for the user."""
    result = await db.execute(
        select(PlaybackSession).where(
            PlaybackSession.session_key == session_key,
            PlaybackSession.user_id == current_user.id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    media_id = session.media_id
    await db.execute(delete(PlaybackSession).where(PlaybackSession.session_key == session_key, PlaybackSession.user_id == current_user.id))
    await db.execute(
        delete(PlaybackProgress).where(
            PlaybackProgress.user_id == current_user.id,
            PlaybackProgress.media_id == media_id,
        )
    )
    await db.commit()
    return {"status": "ok"}

@router.post("/session/{session_key}/complete")
async def complete_manual_session(
    session_key: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Mark as fully watched and end the session."""
    result = await db.execute(
        select(PlaybackSession).where(
            PlaybackSession.session_key == session_key,
            PlaybackSession.user_id == current_user.id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    media_id = session.media_id
    await db.execute(delete(PlaybackSession).where(PlaybackSession.session_key == session_key, PlaybackSession.user_id == current_user.id))
    await db.execute(
        delete(PlaybackProgress).where(
            PlaybackProgress.user_id == current_user.id,
            PlaybackProgress.media_id == media_id,
        )
    )

    now = datetime.utcnow()
    window_minutes = await get_dedup_window_minutes(db, current_user.id)
    if await find_duplicate_watch_event(db, current_user.id, media_id, now, window_minutes) is not None:
        await db.commit()
        return {"status": "ok"}

    event = WatchEvent(
        user_id=current_user.id,
        media_id=media_id,
        watched_at=now,
        completed=True,
        play_count=1,
        progress_percent=1.0,
    )
    db.add(event)
    await db.commit()

    await record_rewatch_progress(db, current_user.id, media_id, event.id)
    await db.commit()

    await watch_delivery.push_watch_state(db, current_user.id, [media_id], watched=True)
    return {"status": "ok"}

