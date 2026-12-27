# ruff: noqa: F401,F821
"""Kodi webhook handlers."""

from . import _shared

globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

def _kodi_episode_matches(media: Media, data: dict, show: Show | None) -> bool:
    """Is a tmdb_id hit really the episode Kodi is playing?"""
    if show is not None and media.show_id is not None and media.show_id != show.id:
        return False
    for field, key in (("season_number", "season_number"), ("episode_number", "episode_number")):
        want = data.get(key)
        if want is not None and getattr(media, field) is not None and getattr(media, field) != want:
            return False
    return True


async def find_or_create_media_kodi(
    data: dict, db: AsyncSession, api_key: str = None, user_id: int | None = None
) -> Media | None:
    series_tmdb_id: Optional[int] = None

    if data["media_type"] == "episode":
        if data.get("tvdb_id"):
            try:
                res = await tmdb.find_by_external_id(data["tvdb_id"], "tvdb_id", api_key=api_key)
                if res.get("tv_results"):
                    series_tmdb_id = res["tv_results"][0]["id"]
            except Exception:
                pass

        if not series_tmdb_id and data.get("imdb_id"):
            try:
                res = await tmdb.find_by_external_id(data["imdb_id"], "imdb_id", api_key=api_key)
                if res.get("tv_results"):
                    series_tmdb_id = res["tv_results"][0]["id"]
            except Exception:
                pass

        if not series_tmdb_id and data.get("series_name"):
            local = await db.execute(select(Show).where(Show.title.ilike(data["series_name"])))
            local_show = local.scalars().first()
            if local_show:
                series_tmdb_id = local_show.tmdb_id
            else:
                try:
                    res = await tmdb.search_shows(data["series_name"], api_key=api_key)
                    if res.get("results"):
                        series_tmdb_id = res["results"][0]["id"]
                except Exception:
                    pass

    # Kodi stores the *show* TMDB id in an episode's uniqueid when its scraper
    # has no episode-level id, so an episode payload's tmdb_id is only a hint.
    episode_tmdb_id_unverified = data["media_type"] == "episode" and bool(data.get("tmdb_id"))
    show = None
    if episode_tmdb_id_unverified and not series_tmdb_id:
        try:
            candidate = int(data["tmdb_id"])
        except (TypeError, ValueError):
            candidate = None
        if candidate:
            local = await db.execute(select(Show).where(Show.tmdb_id == candidate))
            candidate_show = local.scalars().first()
            if candidate_show is not None:
                series_tmdb_id = candidate
                # Already fetched the row above - show_metadata.find_or_create_show below
                # would only repeat this exact query and hit its found-branch
                # again, never its create-from-TMDB one, since a match is
                # what was just confirmed.
                show = candidate_show

    if series_tmdb_id and show is None:
        try:
            show = await show_metadata.find_or_create_show(db, series_tmdb_id, api_key)
        except Exception:
            pass

    if data.get("tmdb_id"):
        result = await db.execute(
            select(Media).where(
                Media.tmdb_id == int(data["tmdb_id"]),
                Media.media_type == MediaType(data["media_type"]),
            )
        )
        media = result.scalars().first()
        if media and episode_tmdb_id_unverified and not _kodi_episode_matches(media, data, show):
            # Show and episode ids share one number space on TMDB, so an
            # unverified id can land on an unrelated episode. Fall through to
            # the show + season/episode lookup instead.
            media = None
        if media:
            if media.media_type == MediaType.episode and media.show_id is None and show:
                media.show_id = show.id
                tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, user_id)
                await enrich_media(
                    media, api_key=api_key, series_tmdb_id=series_tmdb_id,
                    tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
                )
            return media

    if data["media_type"] == "movie":
        local_q = select(Media).where(Media.media_type == MediaType.movie, Media.title.ilike(data["title"]))
        if data.get("year"):
            local_q = local_q.where(Media.release_date.like(f"{data['year']}%"))
        media = (await db.execute(local_q)).scalars().first()
        if media:
            return media
        try:
            search_res = await tmdb.search_movies(data["title"], year=data.get("year"), api_key=api_key)
            if search_res.get("results"):
                tmdb_movie = search_res["results"][0]
                data["tmdb_id"] = str(tmdb_movie["id"])
                result = await db.execute(
                    select(Media).where(Media.tmdb_id == tmdb_movie["id"], Media.media_type == MediaType.movie)
                )
                media = result.scalars().first()
                if media:
                    return media
        except Exception:
            pass

    if (
        data["media_type"] == "episode"
        and show
        and data.get("season_number") is not None
        and data.get("episode_number") is not None
    ):
        result = await db.execute(
            select(Media).where(
                Media.media_type == MediaType.episode,
                Media.show_id == show.id,
                Media.season_number == data["season_number"],
                Media.episode_number == data["episode_number"],
            )
        )
        media = result.scalars().first()
        if media:
            return media

    if data["media_type"] == "episode" and data.get("season_number") is None:
        if not data.get("tmdb_id") or episode_tmdb_id_unverified:
            return None

    new_tmdb_id = None if episode_tmdb_id_unverified else data.get("tmdb_id")
    if (
        data["media_type"] == "episode"
        and show is None
        and new_tmdb_id is None
        and data.get("season_number") is not None
        and data.get("episode_number") is not None
    ):
        # create_media_safely's unique index skips a null tmdb_id entirely, so
        # without this the next webhook for this same episode (pause/resume/
        # stop, a repeat play) would fail the tmdb_id lookup above and mint a
        # fresh duplicate row every time, forever.
        result = await db.execute(
            select(Media).where(
                Media.media_type == MediaType.episode,
                Media.show_id.is_(None),
                Media.season_number == data["season_number"],
                Media.episode_number == data["episode_number"],
                Media.title.ilike(data["title"]),
            )
        )
        media = result.scalars().first()
        if media:
            return media

    media, _created = await create_media_safely(
        db,
        int(new_tmdb_id) if new_tmdb_id else None,
        MediaType(data["media_type"]),
        title=data["title"],
        season_number=data.get("season_number"),
        episode_number=data.get("episode_number"),
        show_id=show.id if show else None,
    )
    if show and series_tmdb_id:
        tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, user_id)
        media = await enrich_media_safely(
            db, media, api_key=api_key, series_tmdb_id=series_tmdb_id,
            tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
        )
    else:
        await enrich_media(media, api_key=api_key)
    return media


async def _handle_kodi_webhook(request: Request, db: AsyncSession, user: User):
    body = await request.body()
    if not body:
        return {"status": "ignored", "reason": "empty body"}

    try:
        payload = await request.json()
    except Exception:
        return {"status": "ignored", "reason": "invalid JSON"}

    data = webhook_payloads.parse_kodi_payload(payload)
    if not data:
        return {"status": "ignored"}

    notification_type = data["notification_type"]

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))
    settings = settings_result.scalar_one_or_none()
    window_minutes = dedup_window_from_settings(settings)
    tmdb_key = await settings_store.get_effective_tmdb_key(db, settings)

    media = await find_or_create_media_kodi(data, db, api_key=tmdb_key, user_id=user.id)
    if media is None:
        return {"status": "ignored", "reason": "could not identify media"}
    await _backfill_kodi_runtime(db, media, data, tmdb_key)

    session_key = f"kodi:{user.id}:{data['session_id']}"

    if notification_type == "play":
        session = await _get_or_open_session(db, session_key, "kodi", user.id, media.id)
        session.state = "playing"
        session.updated_at = datetime.utcnow()
        await db.commit()
        await scrobble_delivery.forward(settings, media, "start", data["progress_percent"], db=db)

    elif notification_type == "resume":
        session = await _get_or_open_session(db, session_key, "kodi", user.id, media.id)
        session.state = "playing"
        session.progress_percent = data["progress_percent"]
        session.progress_seconds = data["progress_seconds"]
        session.updated_at = datetime.utcnow()
        await db.commit()
        await scrobble_delivery.forward(settings, media, "start", data["progress_percent"], db=db)

    elif notification_type == "pause":
        result = await db.execute(select(PlaybackSession).where(PlaybackSession.session_key == session_key))
        session = result.scalar_one_or_none()
        if session:
            session.state = "paused"
            session.progress_percent = data["progress_percent"]
            session.progress_seconds = data["progress_seconds"]
            session.updated_at = datetime.utcnow()
            await db.commit()
        await scrobble_delivery.forward(settings, media, "pause", data["progress_percent"], db=db)

    elif notification_type == "progress":
        session = await _get_or_open_session(db, session_key, "kodi", user.id, media.id)
        session.state = "paused" if data["is_paused"] else "playing"
        session.progress_percent = data["progress_percent"]
        session.progress_seconds = data["progress_seconds"]
        session.updated_at = datetime.utcnow()
        await db.commit()

    elif notification_type == "stop":
        # A library mark-as-watched of something Scrob already has a play for
        # adds nothing. Without this, Kodi echoing back a playcount Scrob just
        # synced to it was recorded as a brand new play each time, and the
        # growing count made the next sync write it to Kodi again, forever.
        if data.get("library_update"):
            already = await db.execute(
                select(func.count()).select_from(WatchEvent).where(
                    WatchEvent.user_id == user.id,
                    WatchEvent.media_id == media.id,
                )
            )
            if already.scalar_one() > 0:
                return {"status": "ignored", "reason": "already watched", "title": data["title"]}

        progress_percent = data["progress_percent"] or 0.0
        progress_seconds = data["progress_seconds"] or 0
        completed = data.get("ended") or progress_percent >= 0.90
        if completed or progress_percent > 0.05:
            await _write_watch_event(db, user.id, media.id, progress_percent, progress_seconds, completed, window_minutes)
        await db.commit()
        await scrobble_delivery.forward(settings, media, "stop", progress_percent, db=db)

    return {"status": "ok", "event": notification_type, "title": data["title"]}
