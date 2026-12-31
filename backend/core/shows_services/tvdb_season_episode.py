# ruff: noqa
from ._shared import *

async def get_tvdb_season(
    tvdb_id: int,
    season_number: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await settings_store.get_user_tvdb_key(db, effective_user_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw_series, raw_episodes = await asyncio.gather(
            tvdb_client.get_series(tvdb_id, api_key),
            tvdb_client.get_series_episodes(tvdb_id, season_number, api_key, language=tvdb_lang),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw_series, language=tvdb_lang)
    eps = [tvdb_client.format_episode(e) for e in raw_episodes]

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    show_result = await db.execute(
        select(ShowModel).where(
            or_(
                ShowModel.tvdb_id == tvdb_id,
                ShowModel.tmdb_id == series_tmdb_id,
            )
        )
    )
    show = show_result.scalar_one_or_none()
    if show is None:
        if series_tmdb_id:
            tmdb_api_key_for_show = await settings_store.get_user_tmdb_key(db, effective_user_id)
            show = await show_metadata.find_or_create_show(db, series_tmdb_id, tmdb_api_key_for_show)
        else:
            # Show has no TMDB presence at all â€” mirrors the "resolve an
            # unmatched show to TVDB" flow in routers/sync.py.
            show = ShowModel(
                tvdb_id=tvdb_id,
                tmdb_id=None,
                canonical_source="tvdb",
                title=show_data.get("title") or f"TVDB #{tvdb_id}",
                original_title=show_data.get("original_title"),
                overview=show_data.get("overview"),
                poster_path=show_data.get("poster_path"),
                backdrop_path=show_data.get("backdrop_path"),
                status=show_data.get("status"),
                first_air_date=show_data.get("first_air_date"),
                last_air_date=show_data.get("last_air_date"),
                tmdb_data={**tvdb_fields(show_data), "seasons": show_data.get("seasons", []), "genres": show_data.get("genres", []), "source": "tvdb"},
            )
            db.add(show)
            await db.flush()

    # Link this Show to its TVDB id (see #101 â€” mark-as-watched/collect
    # endpoints only ever look shows up by tmdb_id, so without this they can
    # never fall back to TVDB for episodes TMDB doesn't have). Also backfill
    # poster/backdrop/overview from TVDB when TMDB's own entry lacks them â€”
    # common for a sparsely-listed show. Never overwrite an existing
    # different tvdb_id link (it's unique).
    show_changed = await link_show_ids(db, show, tvdb_id=tvdb_id)
    if not show.poster_path and show_data.get("poster_path"):
        show.poster_path = show_data["poster_path"]
        show_changed = True
    if not show.backdrop_path and show_data.get("backdrop_path"):
        show.backdrop_path = show_data["backdrop_path"]
        show_changed = True
    if not show.overview and show_data.get("overview"):
        show.overview = show_data["overview"]
        show_changed = True
    if show_changed:
        await db.flush()
        await db.commit()

    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            EpisodeOrderMapping.tvdb_season_number == season_number,
        )
    ) if series_tmdb_id else None
    mappings = list(mapping_result.scalars().all()) if mapping_result else []
    base_season_meta = next(
        (
            season
            for season in show_data["seasons"]
            if season["season_number"] == season_number
        ),
        {},
    )
    tmdb_api_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    enriched_seasons, _ = await _enrich_tvdb_seasons(
        [base_season_meta] if base_season_meta else [],
        mappings,
        tvdb_api_key=api_key,
        tvdb_language=tvdb_lang,
        series_tmdb_id=series_tmdb_id,
        tmdb_api_key=tmdb_api_key,
        metadata_language=metadata_lang,
    )
    season_meta = enriched_seasons[0] if enriched_seasons else base_season_meta
    show_data["seasons"] = [
        season_meta if season["season_number"] == season_number else season
        for season in show_data["seasons"]
    ]
    mapping_by_tvdb_id = {mapping.tvdb_id: mapping for mapping in mappings}
    mapping_by_position = {
        (mapping.tvdb_season_number, mapping.tvdb_episode_number): mapping
        for mapping in mappings
    }

    local_ep_map: dict[tuple[int, int], Media] = {}
    if show:
        ep_result = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
            )
        )
        local_eps = list(ep_result.scalars().all())
        local_ep_map = {
            (episode.season_number, episode.episode_number): episode
            for episode in local_eps
            if episode.season_number is not None and episode.episode_number is not None
        }

    mapped_rows: list[tuple[dict, EpisodeOrderMapping | None, Media | None, bool]] = []
    created_any = False
    for episode in eps:
        unmatched_ep = False
        mapping = mapping_by_tvdb_id.get(episode.get("tvdb_id"))
        if not mapping:
            mapping = mapping_by_position.get(
                (season_number, episode.get("episode_number"))
            )
        if mapping:
            local_episode = local_ep_map.get(
                (mapping.tmdb_season_number, mapping.tmdb_episode_number)
            )
        else:
            # No mapping for this specific TVDB episode â€” fall back to matching
            # by raw position rather than reporting it as missing from the library.
            local_episode = local_ep_map.get(
                (season_number, episode.get("episode_number"))
            )
            ep_num = episode.get("episode_number")
            if not local_episode and ep_num is not None:
                if show.tmdb_id and tmdb_season_covers(show.tmdb_data, season_number, ep_num):
                    # TMDB plausibly has this episode too, just not matched
                    # yet â€” don't guess; point at "Refresh Metadata" instead.
                    unmatched_ep = True
                else:
                    # Confidently absent from TMDB (see #101) â€” create/enrich
                    # now so this listing (and mark-as-watched from it) is
                    # accurate immediately, not just after visiting the
                    # episode's own detail page.
                    local_episode = Media(
                        media_type=MediaType.episode,
                        show_id=show.id,
                        season_number=season_number,
                        episode_number=ep_num,
                    )
                    # tmdb_id isn't known until enrich_episode_from_tvdb resolves
                    # it, so this can't go through create_media_safely up front -
                    # flushed explicitly here instead, inside a savepoint, so a
                    # conflict with a concurrently-created row for this exact
                    # episode is caught right here rather than at the batched
                    # commit below.
                    await enrich_episode_from_tvdb(local_episode, episode)
                    try:
                        async with db.begin_nested():
                            db.add(local_episode)
                            await db.flush()
                    except IntegrityError:
                        existing_result = await db.execute(
                            select(Media)
                            .where(Media.tvdb_id == local_episode.tvdb_id, Media.media_type == MediaType.episode)
                            .order_by(Media.id)
                        )
                        existing = existing_result.scalars().first()
                        if not existing:
                            raise
                        local_episode = existing
                    local_ep_map[(season_number, ep_num)] = local_episode
                    created_any = True
        mapped_rows.append((episode, mapping, local_episode, unmatched_ep))

    if created_any:
        await db.commit()

    local_media_ids = list({
        local_episode.id
        for _, _, local_episode, _ in mapped_rows
        if local_episode
    })
    watched_ep_ids: set[int] = set()
    collected_ep_ids: set[int] = set()
    episode_ratings: dict[int, float] = {}
    if local_media_ids:
        active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
        if active_rewatch:
            watched_q = await db.execute(
                select(RewatchProgress.media_id)
                .where(
                    RewatchProgress.rewatch_id == active_rewatch.id,
                    RewatchProgress.media_id.in_(local_media_ids),
                )
                .distinct()
            )
        else:
            watched_q = await db.execute(
                select(WatchEvent.media_id)
                .where(
                    WatchEvent.user_id == effective_user_id,
                    WatchEvent.media_id.in_(local_media_ids),
                )
                .distinct()
            )
        watched_ep_ids = {row[0] for row in watched_q.all()}
        collected_q = await db.execute(
            select(Collection.media_id)
            .where(
                Collection.user_id == effective_user_id,
                Collection.media_id.in_(local_media_ids),
            )
            .distinct()
        )
        collected_ep_ids = {row[0] for row in collected_q.all()}
        episode_ratings_q = await db.execute(
            select(Rating.media_id, Rating.rating).where(
                Rating.user_id == effective_user_id,
                Rating.media_id.in_(local_media_ids),
                Rating.season_number.is_(None),
            )
        )
        episode_ratings = dict(episode_ratings_q.all())

    season_user_rating = None
    season_in_lists: list[int] = []
    if series_tmdb_id:
        show_media_result = await db.execute(
            select(Media).where(
                Media.tmdb_id == series_tmdb_id,
                Media.media_type == MediaType.series,
            )
        )
        show_media = show_media_result.scalar_one_or_none()
        if show_media:
            season_rating_result = await db.execute(
                select(Rating.rating).where(
                    Rating.user_id == effective_user_id,
                    Rating.media_id == show_media.id,
                    Rating.season_number == season_number,
                    Rating.episode_order == "tvdb",
                )
            )
            season_user_rating = season_rating_result.scalar_one_or_none()

            season_lists_result = await db.execute(
                select(ListItem.list_id)
                .join(UserList, UserList.id == ListItem.list_id)
                .where(
                    ListItem.media_id == show_media.id,
                    ListItem.season_number == season_number,
                    UserList.user_id == effective_user_id,
                )
            )
            season_in_lists = [r[0] for r in season_lists_result.all()]

    # Batched list membership per episode - same pattern as the TMDB-native
    # season endpoint above (episode_in_lists). Previously hardcoded to [] for
    # every episode here, so a TVDB-ordered show's season page never reflected
    # list membership even though adding/removing worked correctly underneath.
    ep_resolved_tmdb_ids = [
        (mapping.tmdb_episode_id if mapping else (local_episode.tmdb_id if local_episode else None))
        for _episode, mapping, local_episode, _unmatched_ep in mapped_rows
    ]
    # Keyed on the local Media id, not tmdb_id - a TVDB-only episode has no
    # tmdb_id at all (migration tvdb1st), and list items reference media.id.
    tvdb_episode_in_lists: dict[int, list[int]] = {}
    _present_local_ids = [local_episode.id for _e, _m, local_episode, _u in mapped_rows if local_episode]
    if _present_local_ids:
        user_lists_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
        user_list_ids = [r[0] for r in user_lists_q.all()]
        if user_list_ids:
            ep_lists_q = await db.execute(
                select(ListItem.media_id, ListItem.list_id)
                .where(
                    ListItem.media_id.in_(_present_local_ids),
                    ListItem.list_id.in_(user_list_ids),
                )
                .distinct()
            )
            for ep_media_id, list_id in ep_lists_q.all():
                tvdb_episode_in_lists.setdefault(ep_media_id, []).append(list_id)

    enriched_eps = []
    for (episode, mapping, local_episode, unmatched_ep), ep_tmdb_id in zip(mapped_rows, ep_resolved_tmdb_ids):
        enriched_eps.append({
            **episode,
            "id": local_episode.id if local_episode else None,
            "tmdb_id": ep_tmdb_id,
            "tvdb_id": (local_episode.tvdb_id if local_episode and local_episode.tvdb_id else episode.get("tvdb_id")),
            "show_tmdb_id": series_tmdb_id,
            "tmdb_season_number": mapping.tmdb_season_number if mapping else season_number,
            "tmdb_episode_number": mapping.tmdb_episode_number if mapping else episode.get("episode_number"),
            "unmatched": unmatched_ep,
            "in_library": local_episode.id in collected_ep_ids if local_episode else False,
            "watched": local_episode.id in watched_ep_ids if local_episode else False,
            "user_rating": episode_ratings.get(local_episode.id) if local_episode else None,
            "in_lists": tvdb_episode_in_lists.get(local_episode.id, []) if local_episode else [],
        })

    total_eps = len(eps)
    season_in_library = bool(collected_ep_ids)
    season_collection_pct = min(100, int((len(collected_ep_ids) / total_eps) * 100)) if total_eps else 0
    season_watched = total_eps > 0 and len(watched_ep_ids) >= total_eps
    season_watch_pct = min(100, int((len(watched_ep_ids) / total_eps) * 100)) if total_eps else 0
    season_watch_started = len(watched_ep_ids) > 0

    return {
        "tvdb_id": tvdb_id,
        "season_number": season_number,
        "name": season_meta.get("name") or f"Season {season_number}",
        "overview": season_meta.get("overview"),
        "tmdb_rating": season_meta.get("tmdb_rating"),
        "poster_path": season_meta.get("poster_path"),
        "backdrop_path": show_data["backdrop_path"],
        "air_date": season_meta.get("air_date"),
        "episodes": enriched_eps,
        "season_in_library": season_in_library,
        "season_watched": season_watched,
        "season_watch_pct": season_watch_pct,
        "season_watch_started": season_watch_started,
        "season_collection_pct": season_collection_pct,
        "season_user_rating": season_user_rating,
        "season_in_lists": season_in_lists,
        "show_in_library": bool(show and await db.scalar(
            select(Collection.id).where(
                Collection.user_id == effective_user_id,
                Collection.media_id.in_(select(Media.id).where(Media.show_id == show.id)),
            ).limit(1)
        )) ,
        "show": {
            "id": show.id if show else None,
            "tvdb_id": tvdb_id,
            "tmdb_id": series_tmdb_id,
            "episode_order": "tvdb",
            "title": show_data["title"],
            "poster_path": show_data["poster_path"],
            "backdrop_path": show_data["backdrop_path"],
            "seasons_meta": show_data["seasons"],
        },
    }

async def get_tvdb_episode(
    tvdb_id: int,
    season_number: int,
    episode_number: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await settings_store.get_user_tvdb_key(db, effective_user_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw_series, raw_episodes = await asyncio.gather(
            tvdb_client.get_series(tvdb_id, api_key),
            tvdb_client.get_series_episodes(tvdb_id, season_number, api_key, language=tvdb_lang),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw_series, language=tvdb_lang)
    eps = [tvdb_client.format_episode(e) for e in raw_episodes]
    ep_data = next((e for e in eps if e.get("episode_number") == episode_number), None)
    if not ep_data:
        raise HTTPException(status_code=404, detail="Episode not found")

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    show_result = await db.execute(
        select(ShowModel).where(
            or_(
                ShowModel.tvdb_id == tvdb_id,
                ShowModel.tmdb_id == series_tmdb_id,
            )
        )
    )
    show = show_result.scalar_one_or_none()
    if show is None:
        if series_tmdb_id:
            tmdb_api_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
            show = await show_metadata.find_or_create_show(db, series_tmdb_id, tmdb_api_key)
        else:
            # Show has no TMDB presence at all â€” mirrors the "resolve an
            # unmatched show to TVDB" flow in routers/sync.py.
            show = ShowModel(
                tvdb_id=tvdb_id,
                tmdb_id=None,
                canonical_source="tvdb",
                title=show_data.get("title") or f"TVDB #{tvdb_id}",
                original_title=show_data.get("original_title"),
                overview=show_data.get("overview"),
                poster_path=show_data.get("poster_path"),
                backdrop_path=show_data.get("backdrop_path"),
                status=show_data.get("status"),
                first_air_date=show_data.get("first_air_date"),
                last_air_date=show_data.get("last_air_date"),
                tmdb_data={**tvdb_fields(show_data), "seasons": show_data.get("seasons", []), "genres": show_data.get("genres", []), "source": "tvdb"},
            )
            db.add(show)
            await db.flush()

    # Link this Show to its TVDB id (found-via-tmdb_id and show_metadata.find_or_create_show
    # both leave it unset) so mark-as-watched/collect endpoints â€” which only
    # ever look shows up by tmdb_id â€” can still fall back to TVDB for episodes
    # TMDB doesn't have (see #101). Also backfill poster/backdrop/overview
    # from TVDB when TMDB's own entry lacks them â€” common for a sparsely-
    # listed show. Never overwrite an existing different tvdb_id link.
    show_changed = await link_show_ids(db, show, tvdb_id=tvdb_id)
    if not show.poster_path and show_data.get("poster_path"):
        show.poster_path = show_data["poster_path"]
        show_changed = True
    if not show.backdrop_path and show_data.get("backdrop_path"):
        show.backdrop_path = show_data["backdrop_path"]
        show_changed = True
    if not show.overview and show_data.get("overview"):
        show.overview = show_data["overview"]
        show_changed = True
    if show_changed:
        await db.flush()
        await db.commit()

    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            or_(
                EpisodeOrderMapping.tvdb_id == ep_data.get("tvdb_id"),
                and_(
                    EpisodeOrderMapping.tvdb_season_number == season_number,
                    EpisodeOrderMapping.tvdb_episode_number == episode_number,
                ),
            ),
        )
    ) if series_tmdb_id else None
    mapping = mapping_result.scalars().first() if mapping_result else None

    # No computed mapping â€” figure out whether this episode is confidently
    # absent from TMDB (safe to enrich straight from TVDB and track locally)
    # or merely unmapped-but-maybe-present (ambiguous; don't guess numbers).
    unmatched = False
    if mapping:
        canonical_season = mapping.tmdb_season_number
        canonical_episode = mapping.tmdb_episode_number
    else:
        if show.tmdb_id and tmdb_season_covers(show.tmdb_data, season_number, episode_number):
            # TMDB plausibly has this episode too, just not matched yet â€” don't
            # guess; the frontend points the user at the "refresh"/match action.
            # (show.tmdb_id gates this: without it there's no real TMDB show to
            # check against â€” show.tmdb_data may just be cached TVDB season
            # data from the bare-show-creation branch above, which would
            # trivially "cover" every TVDB episode and defeat this check.)
            canonical_season = season_number
            canonical_episode = episode_number
            unmatched = True
        else:
            # Confidently absent from TMDB (issue #101's exact scenario) â€”
            # create/enrich a local Media row keyed by the raw TVDB numbers so
            # it can be watched/rated/collected like any other episode.
            new_ep_q = await db.execute(
                select(Media).where(
                    Media.show_id == show.id,
                    Media.media_type == MediaType.episode,
                    Media.season_number == season_number,
                    Media.episode_number == episode_number,
                )
            )
            new_ep = new_ep_q.scalars().first()
            if not new_ep:
                new_ep = Media(
                    media_type=MediaType.episode,
                    show_id=show.id,
                    season_number=season_number,
                    episode_number=episode_number,
                )
                # tmdb_id isn't known until enrich_episode_from_tvdb resolves
                # it, so this can't go through create_media_safely up front -
                # flushed explicitly here instead, inside a savepoint, so a
                # conflict with a concurrently-created row for this exact
                # episode is caught right here instead of crashing db.commit().
                await enrich_episode_from_tvdb(new_ep, ep_data)
                try:
                    async with db.begin_nested():
                        db.add(new_ep)
                        await db.flush()
                except IntegrityError:
                    existing_result = await db.execute(
                        select(Media)
                        .where(Media.tvdb_id == new_ep.tvdb_id, Media.media_type == MediaType.episode)
                        .order_by(Media.id)
                    )
                    existing = existing_result.scalars().first()
                    if not existing:
                        raise
                    new_ep = existing
                await db.commit()
            canonical_season = season_number
            canonical_episode = episode_number

    in_library = False
    watched = False
    user_rating = None
    local_ep_id = None
    local_ep = None
    library_info = None
    play_count = 0

    if show and not unmatched:
        local_ep_q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == canonical_season,
                Media.episode_number == canonical_episode,
            )
        )
        local_ep = local_ep_q.scalars().first()
        if local_ep:
            local_ep_id = local_ep.id
            coll_q = await db.execute(
                select(func.count()).select_from(Collection).where(
                    Collection.media_id == local_ep.id,
                    Collection.user_id == effective_user_id,
                )
            )
            in_library = coll_q.scalar_one() > 0
            active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
            if active_rewatch:
                watched_q = await db.execute(
                    select(func.count()).select_from(RewatchProgress).where(
                        RewatchProgress.media_id == local_ep.id,
                        RewatchProgress.rewatch_id == active_rewatch.id,
                    )
                )
            else:
                watched_q = await db.execute(
                    select(func.count()).select_from(WatchEvent).where(
                        WatchEvent.media_id == local_ep.id,
                        WatchEvent.user_id == effective_user_id,
                    )
                )
            play_count = watched_q.scalar_one()
            watched = play_count > 0
            rating_q = await db.execute(
                select(Rating.rating).where(
                    Rating.media_id == local_ep.id,
                    Rating.user_id == effective_user_id,
                    Rating.season_number.is_(None),
                )
            )
            user_rating = rating_q.scalar_one_or_none()

            if in_library:
                coll_file_q = await db.execute(
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(
                        Collection.media_id == local_ep.id,
                        Collection.user_id == effective_user_id,
                    )
                    # Rows from sources with no file details (Nuvio, Stremio) carry no
                    # quality at all, so keep them behind real files or the badge blanks out.
                    .order_by(CollectionFile.resolution.is_(None).asc(), CollectionFile.added_at.desc())
                )
                coll_file = coll_file_q.scalars().first()
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

    cast = tvdb_client.format_cast(raw_series)
    season_meta = next((s for s in show_data["seasons"] if s["season_number"] == season_number), {})

    resolved_tmdb_id = mapping.tmdb_episode_id if mapping else (
        local_ep.tmdb_id if local_ep else None
    )
    # Same pattern as get_episode_detail's TMDB-native sibling - this was
    # previously hardcoded to [], so a TVDB-ordered show's episode page never
    # reflected list membership even though adding/removing worked correctly
    # against the resolved tmdb_id underneath.
    in_lists: list = []
    if resolved_tmdb_id:
        ep_state: dict = {"tmdb_id": resolved_tmdb_id, "type": "episode"}
        await media_presentation.enrich_with_state(db, effective_user_id, [ep_state])
        in_lists = ep_state.get("in_lists", [])
    elif local_ep_id:
        # TVDB-only episode: no tmdb_id to enrich by, but list items reference
        # the local media id so membership is a direct lookup.
        user_list_rows = await db.execute(
            select(ListItem.list_id)
            .join(UserList, UserList.id == ListItem.list_id)
            .where(ListItem.media_id == local_ep_id, UserList.user_id == effective_user_id)
            .distinct()
        )
        in_lists = [r[0] for r in user_list_rows.all()]

    return {
        **ep_data,
        "id": local_ep_id,
        "tmdb_id": resolved_tmdb_id,
        "tvdb_id": (local_ep.tvdb_id if local_ep and local_ep.tvdb_id else ep_data.get("tvdb_id")),
        "show_tmdb_id": series_tmdb_id,
        "tmdb_season_number": canonical_season,
        "tmdb_episode_number": canonical_episode,
        "unmatched": unmatched,
        "in_library": in_library,
        "watched": watched,
        "user_rating": user_rating,
        "play_count": play_count,
        "in_lists": in_lists,
        "library": library_info,
        "cast": cast,
        "episodes": [{"episode_number": e["episode_number"], "name": e["name"]} for e in eps],
        "show": {
            "id": show.id if show else None,
            "tvdb_id": tvdb_id,
            "tmdb_id": series_tmdb_id,
            "episode_order": "tvdb",
            "title": show_data["title"],
            "poster_path": show_data["poster_path"],
            "backdrop_path": show_data["backdrop_path"],
        },
        "season": {
            "name": season_meta.get("name") or f"Season {season_number}",
            "season_number": season_number,
            "poster_path": season_meta.get("poster_path"),
        },
    }
