from .watch_events import SeasonWatchRequest
# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.post("/season")
async def mark_season_watched(
    body: SeasonWatchRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Mark all aired episodes of a season as watched, fetching from TMDB if needed."""
    # 1. Ensure show exists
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

    if body.series_tvdb_id and not show.tvdb_id:
        # Fill-only, and skipped when another show row already holds the id
        # (shows.tvdb_id is unique) - a blind assignment would fail the request.
        if await link_show_ids(db, show, tvdb_id=body.series_tvdb_id):
            await db.flush()
            await db.commit()

    target_positions: set[tuple[int, int]] | None = None
    canonical_seasons = [body.season_number]
    tvdb_fallback_episodes: list[dict] | None = None
    _watch_order = normalize_order_key(body.episode_order)
    if not is_aired_order(_watch_order):
        target_positions = await canonical_pairs_for_display_season(
            db, body.series_tmdb_id, _watch_order, body.season_number
        )
        if not target_positions:
            target_positions = None
            # No positions - tvdb:official with a TVDB-only season can fetch
            # straight from TVDB (#101); other orders must be built first.
            season_on_tmdb = any(
                s.get("season_number") == body.season_number
                for s in (show.tmdb_data or {}).get("seasons", [])
            )
            if _watch_order != "tvdb:official" or season_on_tmdb or not show.tvdb_id:
                raise HTTPException(status_code=400, detail="This episode order is not available for this show")
            import core.tvdb as tvdb_client

            tvdb_api_key = await settings_store.get_user_tvdb_key(db, current_user.id)
            if not tvdb_api_key:
                raise HTTPException(status_code=400, detail="TVDB API key not configured")
            tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))
            try:
                raw_eps = await tvdb_client.get_series_episodes(show.tvdb_id, body.season_number, tvdb_api_key, language=tvdb_lang)
            except Exception as e:
                raise HTTPException(status_code=404, detail=f"TVDB season fetch failed: {e}")
            tvdb_fallback_episodes = [tvdb_client.format_episode(e) for e in raw_eps]
        else:
            canonical_seasons = sorted({season for season, _ in target_positions})

    now = datetime.utcnow()
    today = now.date()
    # "Has this episode aired yet" stays tied to the real current date. When
    # the user does not supply a watch date, this manual mark means today.
    resolved_watched_inferred = body.watched_at is None
    resolved_watched_at = body.watched_at.replace(tzinfo=None) if body.watched_at is not None else now

    all_season_episodes = []
    if tvdb_fallback_episodes is not None:
        existing_q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == body.season_number,
            )
        )
        existing_map = {
            (media.season_number, media.episode_number): media
            for media in existing_q.scalars().all()
        }
        for tvdb_ep in tvdb_fallback_episodes:
            if tvdb_ep.get("episode_number") is None or not _has_aired(tvdb_ep.get("air_date"), today):
                continue
            position = (body.season_number, tvdb_ep["episode_number"])
            existing = existing_map.get(position)
            if existing:
                all_season_episodes.append(existing)
                continue
            new_ep = Media(
                show_id=show.id,
                media_type=MediaType.episode,
                season_number=body.season_number,
                episode_number=tvdb_ep["episode_number"],
            )
            # tmdb_id isn't known until enrich_episode_from_tvdb resolves it, so
            # this can't go through create_media_safely up front - flushed
            # explicitly here instead, inside a savepoint, so a conflict with a
            # concurrently-created row for this exact episode is caught right
            # here instead of failing the whole batch's flush later.
            await enrich_episode_from_tvdb(new_ep, tvdb_ep)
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
            all_season_episodes.append(new_ep)
    else:
        try:
            season_payloads = await asyncio.gather(
                *(
                    tmdb.get_season(
                        body.series_tmdb_id,
                        canonical_season,
                        api_key=api_key,
                    )
                    for canonical_season in canonical_seasons
                )
            )
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"Season not found: {e}")

        existing_q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number.in_(canonical_seasons),
            )
        )
        existing_map = {
            (media.season_number, media.episode_number): media
            for media in existing_q.scalars().all()
        }

        for canonical_season, season_data in zip(canonical_seasons, season_payloads):
            for ep in season_data.get("episodes", []):
                position = (canonical_season, ep["episode_number"])
                if target_positions is not None and position not in target_positions:
                    continue
                air_date_str = ep.get("air_date")
                if not air_date_str:
                    continue
                try:
                    air_date = datetime.strptime(air_date_str, "%Y-%m-%d").date()
                    if air_date > today:
                        continue
                except Exception:
                    continue

                existing = existing_map.get(position)
                if existing:
                    all_season_episodes.append(existing)
                    continue
                new_ep, _created = await create_media_safely(
                    db,
                    ep["id"],
                    MediaType.episode,
                    show_id=show.id,
                    title=ep.get("name") or f"Episode {ep['episode_number']}",
                    season_number=canonical_season,
                    episode_number=ep["episode_number"],
                    poster_path=tmdb.poster_url(ep.get("still_path"), size="w500"),
                    release_date=air_date_str,
                    tmdb_rating=ep.get("vote_average"),
                )
                all_season_episodes.append(new_ep)

    await db.flush() # Get IDs for new episodes

    # 4. Mark all as watched
    if not all_season_episodes:
        return {"status": "ok", "count": 0}

    already_watched = await get_already_watched_for_bulk_mark(
        db, current_user.id, show, [ep.id for ep in all_season_episodes]
    )

    newly_watched = []
    new_events = []
    for ep in all_season_episodes:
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
            new_events.append(event)
            newly_watched.append(ep.id)

    if newly_watched:
        await db.execute(
            delete(PlaybackProgress).where(
                PlaybackProgress.user_id == current_user.id,
                PlaybackProgress.media_id.in_(newly_watched),
            )
        )
    await db.commit()
    if new_events:
        for event in new_events:
            await record_rewatch_progress(db, current_user.id, event.media_id, event.id)
        await db.commit()
    await watch_delivery.push_watch_state(db, current_user.id, newly_watched, watched=True)
    return {"status": "ok", "count": len(newly_watched)}

@router.delete("/season")
async def unwatch_season(
    series_tmdb_id: int = Query(...),
    season_number: int = Query(...),
    episode_order: str | None = Query(None),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Remove all watch events for a season."""
    show_q = await db.execute(select(Show).where(Show.tmdb_id == series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        return {"status": "ok", "count": 0}

    media_filters = [
        Media.show_id == show.id,
        Media.media_type == MediaType.episode,
    ]
    _unwatch_order = normalize_order_key(episode_order)
    if not is_aired_order(_unwatch_order):
        pairs = await canonical_pairs_for_display_season(
            db, series_tmdb_id, _unwatch_order, season_number
        )
        if not pairs:
            season_on_tmdb = any(
                s.get("season_number") == season_number
                for s in (show.tmdb_data or {}).get("seasons", [])
            )
            if season_on_tmdb or _unwatch_order != "tvdb:official":
                return {"status": "ok", "count": 0}
            media_filters.append(Media.season_number == season_number)
        else:
            media_filters.append(or_(*[
                and_(Media.season_number == cs, Media.episode_number == ce)
                for cs, ce in pairs
            ]))
    else:
        media_filters.append(Media.season_number == season_number)

    episodes_q = await db.execute(select(Media.id).where(*media_filters))
    episode_ids = [row[0] for row in episodes_q.all()]
    if not episode_ids:
        return {"status": "ok", "count": 0}

    result = await db.execute(
        delete(WatchEvent).where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.media_id.in_(episode_ids),
        )
    )
    await db.commit()
    await watch_delivery.push_watch_state(db, current_user.id, episode_ids, watched=False)
    return {"status": "ok", "count": result.rowcount}

