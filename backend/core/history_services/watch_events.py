# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.get("/progress")
async def get_progress(
    type: str = Query("watched", pattern="^(watched|collection)$"),
    sort: str = Query("recent"),
    hide_complete: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(60, ge=1, le=200),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Per-show progress for the Progress dashboard (#374), as two independent
    lists picked by `type`:

    - `watched`: every show with at least one watched episode.
    - `collection`: every show with at least one collected episode.

    The two are deliberately not linked - a show you have every episode of
    but have never watched belongs on the collection list and nowhere near
    the watched one, and vice versa. Both `watch_pct` and `collection_pct`
    are still returned for each row as context. Dropped shows are left out
    (same as Next Up); sorting and the hide-completed filter are client-side.

    Episode totals come from stored TMDB metadata only (capped at the last
    aired episode, unaired seasons dropped by their premiere date) - no live
    TMDB call per show, so a still-airing show whose cached metadata lags may
    briefly read a few episodes short. That's the same trade-off
    total_aired_episodes() already documents.
    """
    user_id = current_user.id
    settings = (await db.execute(
        select(UserSettings).where(UserSettings.user_id == user_id)
    )).scalar_one_or_none()
    dropped_show_ids = set(settings.dropped_shows or []) if settings else set()

    if type == "collection":
        membership_join = (Collection, Collection.media_id == Media.id)
        membership_where = Collection.user_id == user_id
    else:
        membership_join = (WatchEvent, WatchEvent.media_id == Media.id)
        membership_where = WatchEvent.user_id == user_id

    started_result = await db.execute(
        select(func.distinct(Media.show_id))
        .join(*membership_join)
        .where(
            membership_where,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
        )
    )
    show_ids = {row[0] for row in started_result.all()} - dropped_show_ids
    if not show_ids:
        return {"shows": [], "page": 1, "page_size": page_size, "total": 0, "total_pages": 1}

    shows_by_id = {
        s.id: s for s in (
            await db.execute(select(Show).where(Show.id.in_(show_ids)))
        ).scalars().all()
    }

    # One pass over every episode row of these shows: distinct watched and
    # distinct collected episode numbers per season (same shape the show
    # detail page's season_stats query produces, just batched across shows).
    watch_a = aliased(WatchEvent)
    coll_a = aliased(Collection)
    season_rows = await db.execute(
        select(
            Media.show_id,
            Media.season_number,
            func.count(func.distinct(
                case((watch_a.id.isnot(None), Media.episode_number), else_=None)
            )),
            func.count(func.distinct(
                case((coll_a.id.isnot(None), Media.episode_number), else_=None)
            )),
        )
        .select_from(Media)
        .outerjoin(watch_a, and_(watch_a.media_id == Media.id, watch_a.user_id == user_id))
        .outerjoin(coll_a, and_(coll_a.media_id == Media.id, coll_a.user_id == user_id))
        .where(
            Media.show_id.in_(show_ids),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.episode_number.isnot(None),
        )
        .group_by(Media.show_id, Media.season_number)
    )
    watched_per_show: dict[int, dict[int, int]] = {}
    collected_per_show: dict[int, dict[int, int]] = {}
    for sid, season_number, watched_count, collected_count in season_rows.all():
        watched_per_show.setdefault(sid, {})[season_number] = watched_count
        collected_per_show.setdefault(sid, {})[season_number] = collected_count

    last_watched_rows = await db.execute(
        select(Media.show_id, func.max(WatchEvent.watched_at))
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.show_id.in_(show_ids))
        .group_by(Media.show_id)
    )
    last_watched = {sid: ts for sid, ts in last_watched_rows.all()}

    shows_out: list[dict] = []
    for sid, show in shows_by_id.items():
        stats = _progress_percentages(
            capped_season_episode_counts(show),
            watched_per_show.get(sid, {}),
            collected_per_show.get(sid, {}),
        )
        if stats is None:
            continue
        ts = last_watched.get(sid)
        shows_out.append({
            "show_id": sid,
            "tmdb_id": show.tmdb_id,
            "tvdb_id": show.tvdb_id,
            "title": show.title,
            "poster_path": show.poster_path,
            "status": show.status,
            **stats,
            "last_watched_at": ts.isoformat() if ts else None,
        })

    done_key = "episodes_collected" if type == "collection" else "episodes_watched"
    pct_key = "collection_pct" if type == "collection" else "watch_pct"

    # A show reaches the "started" query above on any episode row - including a
    # Special, or an episode in a season the cached TMDB metadata doesn't list.
    # _progress_percentages counts neither, so those would show as "0 / 85".
    # Keep a row only if it has real progress on this list's own metric.
    shows_out = [s for s in shows_out if s[done_key] > 0]

    if hide_complete:
        shows_out = [s for s in shows_out if s[pct_key] < 100]

    # "remaining" is episodes left to reach 100% of whichever list this is.
    def _remaining(s: dict) -> int:
        return s["episodes_total"] - s[done_key]

    if sort not in _PROGRESS_SORTS:
        sort = "recent"
    sort_keys = {
        "recent": (lambda s: s["last_watched_at"] or "", True),
        "watch_asc": (lambda s: s["watch_pct"], False),
        "watch_desc": (lambda s: s["watch_pct"], True),
        "collection_asc": (lambda s: s["collection_pct"], False),
        "collection_desc": (lambda s: s["collection_pct"], True),
        "remaining": (_remaining, True),
        "title": (lambda s: s["title"].lower(), False),
    }
    key_fn, reverse = sort_keys[sort]
    # Stable secondary sort by title so equal percentages have a predictable order.
    shows_out.sort(key=lambda s: s["title"].lower())
    shows_out.sort(key=key_fn, reverse=reverse)

    total = len(shows_out)
    total_pages = max(1, (total + page_size - 1) // page_size)
    offset = (page - 1) * page_size
    return {
        "shows": shows_out[offset:offset + page_size],
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }

class SeasonWatchRequest(BaseModel):
    series_tmdb_id: int
    series_tvdb_id: int | None = None  # links the show to TVDB on demand, see #101
    season_number: int
    episode_order: str | None = None
    watched_at: datetime | None = None  # omitted/null = infer from today's manual action

class ShowWatchRequest(BaseModel):
    series_tmdb_id: int
    series_tvdb_id: int | None = None  # links the show to TVDB on demand, see #101
    watched_at: datetime | None = None  # omitted/null = infer from today's manual action

@router.post("", response_model=dict)
async def mark_as_watched(
    event_in: schemas.WatchEventCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    # A watch event is only ever a movie or an episode. Marking a whole show or
    # season watched is a bulk-of-episodes operation and has its own endpoints
    # (/history/show-all, /history/season) - accepting media_type=series here
    # would create a bogus series-level watch event. See #358.
    if event_in.media_type not in (MediaType.movie, MediaType.episode):
        raise HTTPException(
            status_code=422,
            detail="media_type must be 'movie' or 'episode'; use /history/show-all or /history/season to mark a show or season watched",
        )

    if not (event_in.media_id or event_in.tmdb_id or event_in.tvdb_id or event_in.series_tmdb_id or event_in.series_tvdb_id):
        raise HTTPException(status_code=422, detail="One of media_id, tmdb_id or tvdb_id is required")

    # 1. Check if Media exists locally
    media = None
    show = None
    api_key = None
    episode_has_context = (
        event_in.media_type == MediaType.episode
        and (event_in.series_tmdb_id is not None or event_in.series_tvdb_id is not None)
        and event_in.season_number is not None
        and event_in.episode_number is not None
    )

    if episode_has_context:

        api_key = await settings_store.get_user_tmdb_key(db, current_user.id)
        if event_in.series_tmdb_id is not None:
            try:
                show = await show_metadata.find_or_create_show(db, event_in.series_tmdb_id, api_key)
            except Exception as e:
                raise HTTPException(status_code=404, detail=f"TMDB Media not found: {e}")
        else:
            # A TVDB-only show (no TMDB counterpart, canonical_source="tvdb")
            # is only reachable by series_tvdb_id and must already exist
            # locally - its show pages create it from TheTVDB.
            show = await find_show(db, tvdb_id=event_in.series_tvdb_id)
            if show is None:
                raise HTTPException(status_code=404, detail="Show not found locally; open its show page first so it can be created from TheTVDB")

        # Link this show to TVDB right away if the client already knows the id
        # (e.g. a Next Up/list card carrying show_tvdb_id) — don't require the
        # user to have visited the show's TVDB page first for the fallback
        # below to be reachable (see #101). Never overwrite an existing
        # different link (tvdb_id is unique), never claim one another show holds.
        if event_in.series_tvdb_id and not show.tvdb_id:
            if await link_show_ids(db, show, tvdb_id=event_in.series_tvdb_id):
                await db.flush()
                await db.commit()

        # Prefer looking up episodes by their show context since tmdb_id may not
        # be set on Media records created via TVDB or webhook paths.
        ep_result = await db.execute(
            select(Media)
            .where(Media.media_type == MediaType.episode)
            .where(Media.show_id == show.id)
            .where(Media.season_number == event_in.season_number)
            .where(Media.episode_number == event_in.episode_number)
        )
        media = ep_result.scalars().first()

    if not media:
        media = await find_media(
            db, event_in.media_type,
            media_id=event_in.media_id, tmdb_id=event_in.tmdb_id, tvdb_id=event_in.tvdb_id,
        )

    # A previous manual mark may have created the episode before its parent show
    # existed locally. Adopt and re-enrich that orphan now that the UI supplied
    # the complete episode context.
    if media and show and not media.show_id:
        media.show_id = show.id
        media.season_number = event_in.season_number
        media.episode_number = event_in.episode_number
        if not media.poster_path or media.tmdb_data is None:

            tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, current_user.id)
            media = await enrich_media_safely(
                db, media, api_key=api_key, series_tmdb_id=event_in.series_tmdb_id,
                tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
            )

    # 2. If not, create Media record from TMDB
    if not media:
        if api_key is None:

            api_key = await settings_store.get_user_tmdb_key(db, current_user.id)

        try:
            if event_in.media_type == MediaType.movie:
                if not event_in.tmdb_id:
                    raise HTTPException(status_code=404, detail="Movie not found locally and no tmdb_id given to create it")
                data = await tmdb.get_movie(event_in.tmdb_id, api_key=api_key)
                media, _created = await create_media_safely(
                    db, event_in.tmdb_id, event_in.media_type, title=data.get("title")
                )
                await enrich_media(media, api_key=api_key)
            elif episode_has_context:
                ep_data = None
                # A TVDB-canonical show's numbers are TVDB positions - never
                # look them up on TMDB even if the show has a tmdb_id link.
                if show.tmdb_id and show.canonical_source != "tvdb":
                    try:
                        ep_data = await tmdb.get_episode(
                            show.tmdb_id, event_in.season_number, event_in.episode_number, api_key=api_key
                        )
                    except Exception:
                        ep_data = None

                if ep_data:
                    media, _created = await create_media_safely(
                        db,
                        ep_data.get("id"),
                        MediaType.episode,
                        title=ep_data.get("name"),
                        season_number=event_in.season_number,
                        episode_number=event_in.episode_number,
                        show_id=show.id,
                    )
                    await enrich_media(media, api_key=api_key, series_tmdb_id=show.tmdb_id)
                elif show.tvdb_id:
                    # Not on TMDB (e.g. TMDB is sparse for this show, see #101)
                    # — fall back to TVDB, which this show is also linked to.
                    import core.tvdb as tvdb_client

                    tvdb_api_key = await settings_store.get_user_tvdb_key(db, current_user.id)
                    if not tvdb_api_key:
                        raise HTTPException(status_code=404, detail="Episode not found on TMDB, and no TVDB key configured to check TVDB")
                    tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))
                    try:
                        raw_eps = await tvdb_client.get_series_episodes(show.tvdb_id, event_in.season_number, tvdb_api_key, language=tvdb_lang)
                    except Exception as e:
                        raise HTTPException(status_code=404, detail=f"Episode not found on TMDB or TVDB: {e}")
                    tvdb_ep = next(
                        (tvdb_client.format_episode(e) for e in raw_eps if e.get("number") == event_in.episode_number),
                        None,
                    )
                    if not tvdb_ep:
                        raise HTTPException(status_code=404, detail="Episode not found on TMDB or TVDB")
                    media = Media(
                        media_type=MediaType.episode,
                        season_number=event_in.season_number,
                        episode_number=event_in.episode_number,
                        show_id=show.id,
                    )
                    # Flushed inside a savepoint so a conflict with a
                    # concurrently-created row for this exact episode is caught
                    # right here instead of poisoning the whole transaction.
                    resolved_tvdb_id = None
                    try:
                        async with db.begin_nested():
                            db.add(media)
                            await db.flush()
                            await enrich_episode_from_tvdb(media, tvdb_ep)
                            resolved_tvdb_id = media.tvdb_id
                            await db.flush()
                    except IntegrityError:
                        existing_result = await db.execute(
                            select(Media)
                            .where(Media.tvdb_id == resolved_tvdb_id, Media.media_type == MediaType.episode)
                            .order_by(Media.id)
                        )
                        existing = existing_result.scalars().first()
                        if not existing:
                            raise
                        media = existing
                else:
                    raise HTTPException(status_code=404, detail="Episode not found on TMDB")
            else:
                raise HTTPException(status_code=404, detail="Episode context required (series_tmdb_id, season_number, episode_number)")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"TMDB Media not found: {e}")

    # 3. Create WatchEvent
    # A manual watched action without an explicit date means "today". The
    # date is inferred from the user's action and can later be corrected by a
    # provider history import.
    date_inferred = event_in.watched_at is None
    watched_at = normalize_watch_datetime(event_in.watched_at) if event_in.watched_at is not None else inferred_watch_datetime()
    if event_in.completed and not event_in.force:
        window_minutes = await get_dedup_window_minutes(db, current_user.id)
        duplicate = await find_duplicate_watch_event(db, current_user.id, media.id, watched_at, window_minutes)
        if duplicate is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "duplicate_watch",
                    "message": "This looks like a duplicate of an existing watch. Add anyway?",
                    "existing_event_id": duplicate.id,
                    "existing_watched_at": duplicate.watched_at.isoformat() if duplicate.watched_at else None,
                },
            )

    event = WatchEvent(
        user_id=current_user.id,
        media_id=media.id,
        watched_at=watched_at,
        date_inferred=date_inferred,
        completed=event_in.completed,
        play_count=1,
        progress_percent=1.0 if event_in.completed else 0.0,
    )
    db.add(event)
    if event_in.completed:
        await db.execute(
            delete(PlaybackProgress).where(
                PlaybackProgress.user_id == current_user.id,
                PlaybackProgress.media_id == media.id,
            )
        )
    await db.commit()

    if event_in.completed:
        await record_rewatch_progress(db, current_user.id, media.id, event.id)
        await db.commit()

        # Keep legacy history writes visible in AnyList's independent tracking
        # state without importing unrelated historical titles as a side effect.
        root_media_id = media.id
        if media.media_type == MediaType.episode and media.show_id:
            show_row = await db.get(Show, media.show_id)
            if show_row:
                clauses = []
                if show_row.tmdb_id:
                    clauses.append(and_(Media.media_type == MediaType.series, Media.tmdb_id == show_row.tmdb_id))
                if show_row.tvdb_id:
                    clauses.append(and_(Media.media_type == MediaType.series, Media.tvdb_id == show_row.tvdb_id))
                if clauses:
                    root_media_id = (await db.execute(select(Media.id).where(or_(*clauses)).limit(1))).scalar_one_or_none() or media.id

        deleted = (await db.execute(select(TrackingDeletion.id).where(
            TrackingDeletion.user_id == current_user.id,
            TrackingDeletion.media_id == root_media_id,
        ))).scalar_one_or_none()
        root_media = await db.get(Media, root_media_id)
        entry = (await db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == current_user.id, TrackedEntry.media_id == root_media_id,
        ))).scalar_one_or_none()
        if root_media and root_media.media_type in (MediaType.movie, MediaType.series) and not deleted:
            previous_status = entry.status if entry else None
            previous_start_date = entry.start_date if entry else None
            previous_progress = entry.progress if entry else 0
            watched_count = 1
            progress_value = 1
            complete = root_media.media_type == MediaType.movie
            if root_media.media_type == MediaType.series:
                episodes = (await db.execute(select(Media).where(
                    Media.show_id == media.show_id, Media.media_type == MediaType.episode,
                    Media.season_number > 0, Media.release_date.is_not(None),
                    Media.release_date <= date.today().isoformat(),
                ).order_by(Media.season_number, Media.episode_number))).scalars().all()
                watched_ids = set((await db.execute(select(WatchEvent.media_id).where(
                    WatchEvent.user_id == current_user.id, WatchEvent.completed.is_(True),
                    WatchEvent.media_id.in_([row.id for row in episodes]),
                ))).scalars()) if episodes else set()
                last = max((index for index, row in enumerate(episodes) if row.id in watched_ids), default=-1)
                watched_count = last + 1 if last >= 0 else len(watched_ids)
                complete = bool((root_media.tmdb_data or {}).get('tracking_catalogue_refreshed_at')
                                and episodes and watched_count == len(episodes))
                progress_value = watched_count if episodes else (entry.progress if entry else 0)
                if last >= 0:
                    for episode in episodes[:last + 1]:
                        if episode.id not in watched_ids:
                            db.add(WatchEvent(user_id=current_user.id, media_id=episode.id,
                                              completed=True, watched_at=watched_at,
                                              date_inferred=True))

            from core.tracking_rules import observed_status, default_dates
            from core.status_provenance import mark_status_change
            next_status = observed_status(previous_status, complete, True)
            if entry is None:
                entry = TrackedEntry(
                    user_id=current_user.id, media_id=root_media_id, status=next_status,
                    progress=watched_count, rating_mode='manual', season_scores={},
                    favorite=False, rewatch_count=0,
                )
                db.add(entry)
            entry.progress = progress_value
            entry.status = next_status
            entry.start_date, entry.finish_date = default_dates(
                previous_status, next_status, entry.start_date, entry.finish_date,
                datetime.now(timezone.utc).date(),
            )
            if next_status != previous_status:
                mark_status_change(entry, 'history-api')
            await db.flush()
            from core.activity import record_daily_activity, record_progress_activity
            from core.tracking_rules import effective_score
            activity_score = effective_score(entry.rating_mode, entry.manual_score, entry.season_scores)
            if root_media.media_type == MediaType.series:
                if entry.progress != previous_progress or next_status != previous_status:
                    await record_progress_activity(db,user_id=current_user.id,media=root_media,
                        # Only the explicitly logged episode is today's activity.
                        previous_progress=previous_progress,progress=entry.progress,
                        added_episode_ids={media.id} if entry.progress != previous_progress else set(),
                        status=entry.status,score=activity_score,
                        status_changed=next_status != previous_status and entry.progress == previous_progress,
                        previous_status=previous_status,
                        first_watching=previous_start_date is None and previous_status != 'watching')
            else:
                await record_daily_activity(db,user_id=current_user.id,media_id=root_media_id,
                    status=entry.status,score=activity_score,status_changed=next_status != previous_status,
                    previous_status=previous_status,
                    first_watching=previous_start_date is None and previous_status != 'watching')
            await db.commit()

    # 4. Push to media servers if outbound push is enabled
    if event_in.completed:
        await watch_delivery.push_watch_state(
            db, current_user.id, [media.id], watched=True,
            watched_at_by_media={media.id: watched_at},
        )

    return {"status": "ok", "message": f"Marked {media.title} as watched"}

@router.get("/item-events")
async def get_item_events(
    media_type: MediaType = Query(...),
    tmdb_id: int | None = Query(None),
    tvdb_id: int | None = Query(None),
    media_id: int | None = Query(None),
    series_tmdb_id: int | None = Query(None),
    series_tvdb_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Return all completed watch events for a specific movie or episode,
    plus whether it currently counts as watched. Full play history is always
    returned as-is - but for an episode whose show has an active rewatch,
    "watched" reflects that rewatch's own progress rather than raw history,
    since a pre-rewatch play shouldn't make an episode look watched again.

    The item is identified by any one of media_id / tmdb_id / tvdb_id (a
    TVDB-only episode has no tmdb_id - see core/identity.py)."""
    if not (tmdb_id or tvdb_id or media_id):
        raise HTTPException(status_code=400, detail="One of tmdb_id, tvdb_id or media_id is required")
    if media_id:
        id_clause = Media.id == media_id
    elif tmdb_id:
        id_clause = Media.tmdb_id == tmdb_id
    else:
        id_clause = Media.tvdb_id == tvdb_id
    query = (
        select(WatchEvent, Media.id)
        .join(Media, Media.id == WatchEvent.media_id)
        .where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.completed == True,
            id_clause,
            Media.media_type == media_type,
        )
        .order_by(WatchEvent.watched_at.desc().nulls_last(), WatchEvent.id.desc())
    )
    result = await db.execute(query)
    rows = result.all()
    events = [row[0] for row in rows]
    resolved_media_id = rows[0][1] if rows else None

    watched = len(events) > 0
    if media_type == MediaType.episode and (series_tmdb_id or series_tvdb_id):
        show = await find_show(db, tmdb_id=series_tmdb_id, tvdb_id=series_tvdb_id)
        if show:
            active_rewatch = await get_active_rewatch(db, current_user.id, show.id)
            if active_rewatch:
                if resolved_media_id is None:
                    media_row = await find_media(
                        db, MediaType.episode, media_id=media_id, tmdb_id=tmdb_id, tvdb_id=tvdb_id,
                    )
                    resolved_media_id = media_row.id if media_row else None
                media_id = resolved_media_id
                watched = False
                if media_id is not None:
                    progress_q = await db.execute(
                        select(RewatchProgress.id).where(
                            RewatchProgress.rewatch_id == active_rewatch.id,
                            RewatchProgress.media_id == media_id,
                        )
                    )
                    watched = progress_q.scalar_one_or_none() is not None

    return {
        "watched": watched,
        "events": [
            {"id": e.id, "watched_at": e.watched_at.isoformat() if e.watched_at else None}
            for e in events
        ],
    }

@router.delete("/event/{event_id}")
async def delete_single_event(
    event_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Delete a single watch event by its ID."""
    result = await db.execute(
        select(WatchEvent).where(
            WatchEvent.id == event_id,
            WatchEvent.user_id == current_user.id,
        )
    )
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    media_id = event.media_id
    await db.execute(
        delete(WatchEvent).where(
            WatchEvent.id == event_id,
            WatchEvent.user_id == current_user.id,
        )
    )
    await db.commit()

    # Only push "unwatched" to connected services if no events remain for this media
    remaining = await db.execute(
        select(func.count()).where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.media_id == media_id,
        )
    )
    if remaining.scalar() == 0:
        await watch_delivery.push_watch_state(db, current_user.id, [media_id], watched=False)

    return {"status": "ok"}

@router.delete("")
async def clear_history(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    # Any active rewatch is meaningless once its underlying history is gone -
    # RewatchProgress cascades from WatchEvent deletion already, but the
    # ShowRewatch "currently rewatching" marker itself doesn't depend on any
    # WatchEvent and would otherwise survive a full clear, stuck at 0
    # progress forever with nothing left to progress it.
    media_ids = set((await db.execute(select(WatchEvent.media_id).where(
        WatchEvent.user_id == current_user.id,
    ))).scalars())
    await db.execute(delete(ShowRewatch).where(ShowRewatch.user_id == current_user.id))
    await db.execute(delete(WatchEvent).where(WatchEvent.user_id == current_user.id))
    # Continue Watching is sourced from PlaybackProgress, not WatchEvent -
    # without this, in-progress items kept showing up there after a clear.
    await db.execute(delete(PlaybackProgress).where(PlaybackProgress.user_id == current_user.id))
    if media_ids:
        from core.watch_intents import queue_watch_intents
        await queue_watch_intents(db, current_user.id, media_ids)
    await db.commit()
    if media_ids:
        from core.watch_intents import dispatch_watch_intents
        await dispatch_watch_intents(db, current_user.id)
    return {"status": "ok", "message": "Watch history cleared"}

@router.delete("/item")
async def unwatch_item(
    tmdb_id: int | None = Query(None),
    tvdb_id: int | None = Query(None),
    media_id: int | None = Query(None, alias="id"),
    media_type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Remove all watch events for a specific item."""
    if not (tmdb_id or tvdb_id or media_id):
        raise HTTPException(status_code=400, detail="One of tmdb_id, tvdb_id or id is required")

    media = await find_media(db, media_type, media_id=media_id, tmdb_id=tmdb_id, tvdb_id=tvdb_id)
    if not media:
        return {"status": "ok", "count": 0}
    await db.execute(
        delete(WatchEvent).where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.media_id == media.id,
        )
    )
    await db.commit()
    await watch_delivery.push_watch_state(db, current_user.id, [media.id], watched=False)
    return {"status": "ok"}

