# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.post("/show-all")
async def mark_show_watched(
    body: ShowWatchRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Mark all aired episodes of all seasons as watched."""
    # 1. Ensure show exists and get its metadata
    show_q = await db.execute(select(Show).where(Show.tmdb_id == body.series_tmdb_id))
    show = show_q.scalar_one_or_none()

    api_key = await settings_store.get_user_tmdb_key(db, current_user.id)
    if not show:
        if not settings_store.check_tmdb_key(api_key):
            raise HTTPException(status_code=404, detail="Show not found and TMDB key not configured")
        data = await tmdb.get_show(body.series_tmdb_id, api_key=api_key)
        show = Show(
            tmdb_id=body.series_tmdb_id,
            title=data.get("name") or "Unknown",
            poster_path=tmdb.poster_url(data.get("poster_path")),
            backdrop_path=tmdb.poster_url(data.get("backdrop_path"), size="w1280"),
            tmdb_rating=data.get("vote_average"),
            status=data.get("status"),
            first_air_date=data.get("first_air_date"),
            tmdb_data={
                "genres": [g["name"] for g in data.get("genres", [])],
                "seasons": [
                    {
                        "season_number": s["season_number"],
                        "episode_count": s["episode_count"],
                        "name": s["name"],
                    } for s in data.get("seasons", [])
                ]
            }
        )
        db.add(show)
        await db.flush()
    else:
        # We need TMDB data for season/episode counts
        if not show.tmdb_data or "seasons" not in show.tmdb_data:
            data = await tmdb.get_show(body.series_tmdb_id, api_key=api_key)
            show.tmdb_data = {
                "genres": [g["name"] for g in data.get("genres", [])],
                "last_episode_to_air": data.get("last_episode_to_air"),
                "seasons": [
                    {
                        "season_number": s["season_number"],
                        "episode_count": s["episode_count"],
                        "name": s["name"],
                    } for s in data.get("seasons", [])
                ]
            }
            await db.flush()

    if body.series_tvdb_id and not show.tvdb_id:
        # Fill-only, and skipped when another show row already holds the id
        # (shows.tvdb_id is unique) - a blind assignment would fail the request.
        if await link_show_ids(db, show, tvdb_id=body.series_tvdb_id):
            await db.flush()
            await db.commit()

    # 2. For each season, fetch episodes and ensure they exist + mark watched
    seasons = [s["season_number"] for s in show.tmdb_data["seasons"] if s["season_number"] > 0]
    all_newly_watched_ids = []
    all_new_events = []

    now = datetime.utcnow()
    today = now.date()
    # See mark_season_watched: aired-cutoff stays tied to the real current date;
    # a manual mark without an explicit date is estimated as today.
    resolved_watched_inferred = body.watched_at is None
    resolved_watched_at = body.watched_at.replace(tzinfo=None) if body.watched_at is not None else now

    for sn in seasons:
        try:
            season_data = await tmdb.get_season(body.series_tmdb_id, sn, api_key=api_key)
        except Exception as exc:
            await db.rollback()
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch season {sn} from TMDB",
            ) from exc

        existing_q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == sn
            )
        )
        existing_map = {m.episode_number: m for m in existing_q.scalars().all()}

        season_eps_to_watch = []
        for ep in season_data.get("episodes", []):
            air_date_str = ep.get("air_date")
            if not air_date_str: continue
            try:
                air_date = datetime.strptime(air_date_str, "%Y-%m-%d").date()
                if air_date > today: continue
            except Exception: continue

            ep_num = ep["episode_number"]
            if ep_num in existing_map:
                season_eps_to_watch.append(existing_map[ep_num])
            else:
                new_ep, _created = await create_media_safely(
                    db,
                    ep["id"],
                    MediaType.episode,
                    show_id=show.id,
                    title=ep.get("name") or f"Episode {ep_num}",
                    season_number=sn,
                    episode_number=ep_num,
                    poster_path=tmdb.poster_url(ep.get("still_path"), size="w500"),
                    release_date=air_date_str,
                    tmdb_rating=ep.get("vote_average"),
                )
                season_eps_to_watch.append(new_ep)

        await db.flush()

        if not season_eps_to_watch: continue

        already_watched = await get_already_watched_for_bulk_mark(
            db, current_user.id, show, [ep.id for ep in season_eps_to_watch]
        )

        for ep in season_eps_to_watch:
            if ep.id not in already_watched:
                event = WatchEvent(
                    user_id=current_user.id,
                    media_id=ep.id,
                    watched_at=resolved_watched_at,
                    date_inferred=resolved_watched_inferred,
                    completed=True,
                    play_count=1,
                    progress_percent=1.0,
                )
                db.add(event)
                all_new_events.append(event)
                all_newly_watched_ids.append(ep.id)

    # 3. Seasons TVDB has but TMDB doesn't (see #101) — mirrors step 2 above
    # but sourced from TVDB, only reachable if this show is also linked to a
    # TVDB id (set once the user visits its TVDB-numbered page).
    if show.tvdb_id:
        import core.tvdb as tvdb_client

        tvdb_api_key = await settings_store.get_user_tvdb_key(db, current_user.id)
        if tvdb_api_key:
            tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))
            tmdb_season_numbers = {s["season_number"] for s in show.tmdb_data.get("seasons", [])}
            try:
                tvdb_show_data = tvdb_client.format_series(await tvdb_client.get_series(show.tvdb_id, tvdb_api_key), language=tvdb_lang)
            except Exception:
                tvdb_show_data = None

            if tvdb_show_data:
                tvdb_only_seasons = [
                    s["season_number"] for s in tvdb_show_data.get("seasons", [])
                    if s.get("season_number") and s["season_number"] > 0 and s["season_number"] not in tmdb_season_numbers
                ]
                for sn in tvdb_only_seasons:
                    try:
                        tvdb_eps = [tvdb_client.format_episode(e) for e in await tvdb_client.get_series_episodes(show.tvdb_id, sn, tvdb_api_key, language=tvdb_lang)]
                    except Exception:
                        continue

                    existing_q = await db.execute(
                        select(Media).where(
                            Media.show_id == show.id,
                            Media.media_type == MediaType.episode,
                            Media.season_number == sn,
                        )
                    )
                    existing_map = {m.episode_number: m for m in existing_q.scalars().all()}

                    season_eps_to_watch = []
                    for ep in tvdb_eps:
                        if ep.get("episode_number") is None or not _has_aired(ep.get("air_date"), today):
                            continue
                        ep_num = ep["episode_number"]
                        if ep_num in existing_map:
                            season_eps_to_watch.append(existing_map[ep_num])
                        else:
                            new_ep = Media(
                                show_id=show.id,
                                media_type=MediaType.episode,
                                season_number=sn,
                                episode_number=ep_num,
                            )
                            # tmdb_id isn't known until enrich_episode_from_tvdb
                            # resolves it, so this can't go through
                            # create_media_safely up front - flushed explicitly
                            # here instead, inside a savepoint, so a conflict
                            # with a concurrently-created row for this exact
                            # episode is caught right here instead of failing
                            # the whole batch's flush later.
                            await enrich_episode_from_tvdb(new_ep, ep)
                            try:
                                async with db.begin_nested():
                                    db.add(new_ep)
                                    await db.flush()
                            except IntegrityError:
                                existing_result = await db.execute(
                                    select(Media)
                                    .where(Media.tmdb_id == new_ep.tmdb_id, Media.media_type == MediaType.episode)
                                    .order_by(Media.id)
                                )
                                existing = existing_result.scalars().first()
                                if not existing:
                                    raise
                                new_ep = existing
                            season_eps_to_watch.append(new_ep)

                    await db.flush()
                    if not season_eps_to_watch:
                        continue

                    already_watched = await get_already_watched_for_bulk_mark(
                        db, current_user.id, show, [ep.id for ep in season_eps_to_watch]
                    )

                    for ep in season_eps_to_watch:
                        if ep.id not in already_watched:
                            event = WatchEvent(
                                user_id=current_user.id,
                                media_id=ep.id,
                                watched_at=resolved_watched_at,
                                date_inferred=resolved_watched_inferred,
                                completed=True,
                                play_count=1,
                                progress_percent=1.0,
                            )
                            db.add(event)
                            all_new_events.append(event)
                            all_newly_watched_ids.append(ep.id)

    if all_newly_watched_ids:
        await db.execute(
            delete(PlaybackProgress).where(
                PlaybackProgress.user_id == current_user.id,
                PlaybackProgress.media_id.in_(all_newly_watched_ids),
            )
        )
    await db.commit()
    if all_new_events:
        for event in all_new_events:
            await record_rewatch_progress(db, current_user.id, event.media_id, event.id)
        await db.commit()
    await watch_delivery.push_watch_state(db, current_user.id, all_newly_watched_ids, watched=True)
    return {"status": "ok", "count": len(all_newly_watched_ids)}

@router.delete("/show-all")
async def unwatch_show(
    series_tmdb_id: int = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Remove all watch events for all episodes of a show."""
    show_q = await db.execute(select(Show).where(Show.tmdb_id == series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        return {"status": "ok", "count": 0}

    episodes_q = await db.execute(
        select(Media.id).where(
            Media.show_id == show.id,
            Media.media_type == MediaType.episode,
        )
    )
    episode_ids = [r[0] for r in episodes_q.all()]
    if not episode_ids:
        return {"status": "ok", "count": 0}

    # Same reasoning as clear_history: an active rewatch for this show is
    # meaningless once all of its history is gone, and would otherwise
    # survive stuck at 0 progress. Unwatching a single season (unwatch_season,
    # above) deliberately doesn't do this - the rewatch may still be
    # legitimately in progress on the show's other seasons.
    await db.execute(delete(ShowRewatch).where(ShowRewatch.user_id == current_user.id, ShowRewatch.show_id == show.id))
    result = await db.execute(
        delete(WatchEvent).where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.media_id.in_(episode_ids),
        )
    )
    await db.commit()
    await watch_delivery.push_watch_state(db, current_user.id, episode_ids, watched=False)
    return {"status": "ok", "count": result.rowcount}

@router.post("/rewatch")
async def start_rewatch(
    series_tmdb_id: int = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Start (or restart) a rewatch cycle for a show. Watch history is never
    touched - this just makes the show/season/episode pages and Next Up
    read watched status from a fresh, empty progress cycle instead of full
    history until it's completed or cancelled. Calling this again while a
    cycle is already active resets it, discarding that cycle's progress."""
    show_q = await db.execute(select(Show).where(Show.tmdb_id == series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found")

    existing = await get_active_rewatch(db, current_user.id, show.id)
    if existing:
        await db.execute(delete(ShowRewatch).where(ShowRewatch.id == existing.id))

    rewatch = ShowRewatch(user_id=current_user.id, show_id=show.id)
    db.add(rewatch)
    await db.commit()
    await db.refresh(rewatch)
    return {"status": "ok", "started_at": rewatch.started_at.isoformat()}

@router.delete("/rewatch")
async def cancel_rewatch(
    series_tmdb_id: int = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Cancel an active rewatch cycle without finishing it. Watch history is
    untouched; the show goes back to reading watched status from full
    history, same as a naturally-completed rewatch."""
    show_q = await db.execute(select(Show).where(Show.tmdb_id == series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found")

    existing = await get_active_rewatch(db, current_user.id, show.id)
    if not existing:
        return {"status": "ok", "cancelled": False}

    await db.execute(delete(ShowRewatch).where(ShowRewatch.id == existing.id))
    await db.commit()
    return {"status": "ok", "cancelled": True}

