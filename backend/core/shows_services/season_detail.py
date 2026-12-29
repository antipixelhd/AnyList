# ruff: noqa
from ._shared import *

async def get_show_season(
    series_tmdb_id: int,
    season_number: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    # 1. Try to find show and local episodes for this season
    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()

    order_pref_row = await get_episode_order(db, effective_user_id, series_tmdb_id)
    order_key = normalize_order_key(order_pref_row.episode_order if order_pref_row else None)
    # `season_number` in the route is a *display* season under a non-aired order.
    ordered_season: tuple[dict, set[tuple[int, int]]] | None = None

    # 2. Always fetch full season data from TMDB for consistent metadata
    api_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    metadata_lang = await get_user_metadata_language(db, effective_user_id)

    if show and not is_aired_order(order_key) and settings_store.check_tmdb_key(api_key):
        season_art = await _tvdb_season_art(
            db, effective_user_id, order_key,
            (order_pref_row.tvdb_id if order_pref_row else None)
            or show.tvdb_id
            or ((show.tmdb_data or {}).get("external_ids") or {}).get("tvdb_id"),
        )
        ordered_season = await _resolve_ordered_season(
            db, series_tmdb_id, order_key, season_number, api_key, metadata_lang, season_art,
        )

    local_episodes = []
    if show:
        ep_query = (
            select(Media)
            .where(Media.media_type == MediaType.episode)
            .where(Media.show_id == show.id)
        )
        if ordered_season:
            # The display season's episodes live in one or more canonical seasons.
            pairs = ordered_season[1]
            ep_query = ep_query.where(
                or_(*[
                    and_(Media.season_number == cs, Media.episode_number == ce)
                    for cs, ce in pairs
                ]) if pairs else False
            )
        else:
            ep_query = ep_query.where(Media.season_number == season_number)
        ep_result = await db.execute(ep_query.order_by(Media.episode_number.asc()))
        local_episodes = ep_result.scalars().all()

    try:
        if settings_store.check_tmdb_key(api_key):
            import asyncio

            # Fetch season and show info (if not local) in parallel
            if not show:
                tmdb_data, tmdb_show_data = await asyncio.gather(
                    tmdb.get_season(series_tmdb_id, season_number, api_key=api_key, language=metadata_lang),
                    tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang),
                )
                show_info = {
                    "id": None,
                    "tmdb_id": series_tmdb_id,
                    "title": tmdb_show_data.get("name"),
                    "poster_path": tmdb.poster_url(tmdb_show_data.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(
                        tmdb_show_data.get("backdrop_path"), size="w1280"
                    ),
                }
            elif ordered_season:
                tmdb_data = ordered_season[0]
                show_info = format_show(show)
            else:
                tmdb_data = await tmdb.get_season(
                    series_tmdb_id, season_number, api_key=api_key, language=metadata_lang
                )
                show_info = format_show(show)

            # Bulk fetch watched state and ratings for episodes in this season
            tmdb_episodes = tmdb_data.get("episodes", [])
            total_in_season = len(tmdb_episodes)
            today_str = date.today().isoformat()
            total_aired_in_season = sum(
                1 for ep in tmdb_episodes
                if ep.get("air_date") and ep["air_date"] <= today_str
            )
            season_ep_tmdb_ids = [
                ep.get("id") for ep in tmdb_episodes if ep.get("id")
            ]

            watched_ep_ids: set = set()
            episode_ratings: dict = {}

            # Find all local Media rows for these episodes (even if show_id is null)
            # and map them by TMDB ID for easy lookup.
            local_media_by_tmdb: dict[int, Media] = {}
            if season_ep_tmdb_ids:
                media_q = await db.execute(
                    select(Media).where(
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids)
                    )
                )
                for m in media_q.scalars().all():
                    local_media_by_tmdb[m.tmdb_id] = m

            local_media_ids = [m.id for m in local_media_by_tmdb.values()]

            if local_media_ids:
                active_rewatch = await get_active_rewatch(db, effective_user_id, show.id) if show else None
                if active_rewatch:
                    watched_q = await db.execute(
                        select(RewatchProgress.media_id).where(
                            RewatchProgress.rewatch_id == active_rewatch.id,
                            RewatchProgress.media_id.in_(local_media_ids),
                        ).distinct()
                    )
                else:
                    watched_q = await db.execute(
                        select(WatchEvent.media_id).where(
                            WatchEvent.user_id == effective_user_id,
                            WatchEvent.media_id.in_(local_media_ids),
                        ).distinct()
                    )
                watched_ep_ids = {r[0] for r in watched_q.all()}

                ep_ratings_q = await db.execute(
                    select(Rating.media_id, Rating.rating).where(
                        Rating.user_id == effective_user_id,
                        Rating.media_id.in_(local_media_ids),
                        Rating.season_number.is_(None),
                    )
                )
                episode_ratings = {r[0]: r[1] for r in ep_ratings_q.all()}

            # Fetch list membership per episode
            episode_in_lists: dict[int, list[int]] = {}
            if local_media_ids:
                user_lists_q = await db.execute(
                    select(UserList.id).where(UserList.user_id == effective_user_id)
                )
                user_list_ids = [r[0] for r in user_lists_q.all()]
                if user_list_ids:
                    ep_lists_q = await db.execute(
                        select(Media.tmdb_id, ListItem.list_id)
                        .join(ListItem, ListItem.media_id == Media.id)
                        .where(
                            Media.id.in_(local_media_ids),
                            ListItem.list_id.in_(user_list_ids),
                        )
                        .distinct()
                    )
                    for ep_tmdb_id, list_id in ep_lists_q.all():
                        episode_in_lists.setdefault(ep_tmdb_id, []).append(list_id)

            # Merge local library status
            local_map = {ep.episode_number: ep for ep in local_episodes}

            # Subquery to check which (season, episode) pairs are in the user collection.
            # Primary path: match by show_id. The outerjoin also catches rows where show_id
            # points to a different DB row for the same TMDB show (duplicate show rows).
            # Under a non-aired order the route season number is a display season, so
            # scope by the canonical (season, episode) pairs the order maps into it.
            coll_show_conditions = [ShowModel.tmdb_id == series_tmdb_id]
            if show:
                coll_show_conditions.insert(0, Media.show_id == show.id)
            if ordered_season:
                _pairs = ordered_season[1]
                season_scope = or_(*[
                    and_(Media.season_number == cs, Media.episode_number == ce)
                    for cs, ce in _pairs
                ]) if _pairs else and_(False)
            else:
                season_scope = Media.season_number == season_number
            user_coll_eps_q = await db.execute(
                select(Media.season_number, Media.episode_number)
                .join(Collection, Collection.media_id == Media.id)
                .outerjoin(ShowModel, ShowModel.id == Media.show_id)
                .where(
                    Collection.user_id == effective_user_id,
                    Media.media_type == MediaType.episode,
                    season_scope,
                    or_(*coll_show_conditions)
                )
                .distinct()
            )
            user_collected_eps = {(r[0], r[1]) for r in user_coll_eps_q.all()}

            # Fallback: also match by TMDB episode ID for rows where show_id is null.
            if season_ep_tmdb_ids:
                tmdb_id_coll_q = await db.execute(
                    select(Media.season_number, Media.episode_number)
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Collection.user_id == effective_user_id,
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids),
                        Media.show_id.is_(None),
                    )
                    .distinct()
                )
                user_collected_eps |= {(r[0], r[1]) for r in tmdb_id_coll_q.all()}

            episodes = []
            for ep in tmdb_episodes:
                ep_num = ep.get("episode_number")
                canon_s = ep.get("_canonical_season", season_number)
                canon_e = ep.get("_canonical_episode", ep_num)
                # tmdb episode id is the order-invariant key; fall back to the
                # aired-numbered local map only when not remapping.
                local_ep = local_media_by_tmdb.get(ep.get("id"))
                if local_ep is None and not ordered_season:
                    local_ep = local_map.get(ep_num)
                local_media_id = local_ep.id if local_ep else None

                is_in_library = (canon_s, canon_e) in user_collected_eps

                episodes.append(
                    {
                        "id": local_media_id,
                        "tmdb_id": ep.get("id"),
                        "type": "episode",
                        "title": ep.get("name"),
                        "overview": ep.get("overview"),
                        "poster_path": tmdb.poster_url(
                            ep.get("still_path"), size="w500"
                        ),
                        "air_date": ep.get("air_date"),
                        "episode_number": ep_num,
                        "season_number": season_number,
                        "canonical_season_number": canon_s,
                        "canonical_episode_number": canon_e,
                        "tmdb_rating": ep.get("vote_average"),
                        "in_library": is_in_library,
                        "runtime": ep.get("runtime"),
                        "watched": local_media_id in watched_ep_ids if local_media_id else False,
                        "user_rating": episode_ratings.get(local_media_id) if local_media_id else None,
                        "in_lists": episode_in_lists.get(ep.get("id"), []),
                    }
                )

            # Store episode translations for library browsing
            if metadata_lang:
                try:
                    for ep_item in episodes:
                        if ep_item.get("id"):
                            await upsert_media_translation(
                                db, ep_item["id"], metadata_lang,
                                ep_item.get("title"),
                                ep_item.get("overview"),
                                None,
                                None,
                            )
                    await db.commit()
                except Exception:
                    pass

            show_state: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
            await media_presentation.enrich_with_state(db, effective_user_id, [show_state])

            # Season-level stats: watched, in_library, collection_pct, user_rating
            collected_in_season = 0
            if ordered_season:
                # Display season - derive straight from the per-episode flags
                # computed above rather than the aired-season-scoped SQL below.
                collected_in_season = sum(1 for ep in episodes if ep.get("in_library"))
            elif show:
                # Count collected episodes in this season.
                # Primary path: match by show_id.
                coll_q = await db.execute(
                    select(func.count(func.distinct(Media.episode_number)))
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Media.show_id == show.id,
                        Media.season_number == season_number,
                        Collection.user_id == effective_user_id,
                        Media.media_type == MediaType.episode,
                        Media.episode_number.isnot(None),
                    )
                )
                collected_in_season = coll_q.scalar_one()

                # Fallback: count any collected episodes matched only by TMDB ID (show_id null).
                # This covers rows created before show_id was reliably set on manual collects.
                if season_ep_tmdb_ids:
                    null_show_coll_q = await db.execute(
                        select(Media.episode_number)
                        .join(Collection, Collection.media_id == Media.id)
                        .where(
                            Collection.user_id == effective_user_id,
                            Media.media_type == MediaType.episode,
                            Media.tmdb_id.in_(season_ep_tmdb_ids),
                            Media.show_id.is_(None),
                            Media.episode_number.isnot(None),
                        )
                        .distinct()
                    )
                    null_show_ep_nums = {r[0] for r in null_show_coll_q.all()}

                    # Merge: avoid double-counting episodes already found via show_id.
                    already_by_show_q = await db.execute(
                        select(Media.episode_number)
                        .join(Collection, Collection.media_id == Media.id)
                        .where(
                            Media.show_id == show.id,
                            Media.season_number == season_number,
                            Collection.user_id == effective_user_id,
                            Media.media_type == MediaType.episode,
                            Media.episode_number.isnot(None),
                        )
                        .distinct()
                    )
                    already_ep_nums = {r[0] for r in already_by_show_q.all()}
                    extra = null_show_ep_nums - already_ep_nums
                    collected_in_season += len(extra)
            elif season_ep_tmdb_ids:
                # If no local show, just count by TMDB IDs
                coll_q = await db.execute(
                    select(func.count(func.distinct(Media.episode_number)))
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Collection.user_id == effective_user_id,
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids),
                        Media.episode_number.isnot(None),
                    )
                )
                collected_in_season = coll_q.scalar_one()

            season_in_library = collected_in_season > 0
            aired_denom = total_aired_in_season if total_aired_in_season > 0 else total_in_season
            season_collection_pct = min(100, int((collected_in_season / aired_denom) * 100)) if aired_denom > 0 else 0

            # Count unique episodes in this season that have been watched
            # episodes list contains "watched": True/False for each episode.
            watched_count = sum(1 for ep in episodes if ep.get("watched"))
            season_watched = watched_count >= aired_denom if aired_denom > 0 else False
            season_watch_pct = min(100, int((watched_count / aired_denom) * 100)) if aired_denom > 0 else 0
            season_watch_started = watched_count > 0

            # Season user rating (stored against show's Media row with season_number)
            season_user_rating = None
            season_in_lists: list[int] = []
            show_media_q = await db.execute(
                select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
            )
            show_media = show_media_q.scalar_one_or_none()
            if show_media:
                rating_q = await db.execute(
                    select(Rating.rating).where(
                        Rating.media_id == show_media.id,
                        Rating.user_id == effective_user_id,
                        Rating.season_number == season_number,
                        (Rating.episode_order == order_key) if ordered_season
                        else Rating.episode_order.is_(None),
                    )
                )
                season_user_rating = rating_q.scalar_one_or_none()

                if not ordered_season:
                    season_lists_q = await db.execute(
                        select(ListItem.list_id)
                        .join(UserList, UserList.id == ListItem.list_id)
                        .where(
                            ListItem.media_id == show_media.id,
                            ListItem.season_number == season_number,
                            UserList.user_id == effective_user_id,
                        )
                    )
                    season_in_lists = [r[0] for r in season_lists_q.all()]

            return {
                "id": tmdb_data.get("id"),
                "tmdb_id": series_tmdb_id,
                "episode_order": order_key,
                "season_number": season_number,
                "name": tmdb_data.get("name"),
                "overview": tmdb_data.get("overview"),
                "poster_path": tmdb_data.get("poster_url") or tmdb.poster_url(tmdb_data.get("poster_path")),
                "backdrop_path": tmdb.poster_url(
                    tmdb_data.get("backdrop_path"), size="w1280"
                ),
                "air_date": tmdb_data.get("air_date"),
                "tmdb_rating": tmdb_data.get("vote_average"),
                "episodes": episodes,
                "show": show_info,
                "show_watched": show_state.get("watched", False),
                "season_watched": season_watched,
                "season_watch_pct": season_watch_pct,
                "season_watch_started": season_watch_started,
                "season_in_library": season_in_library,
                "season_collection_pct": season_collection_pct,
                "season_user_rating": season_user_rating,
                "season_in_lists": season_in_lists,
                "show_in_lists": show_state.get("in_lists", []),
                "show_in_library": show_state.get("collection_pct", 0) > 0,
                "show_collection_pct": show_state.get("collection_pct", 0),
                "show_request_enabled": show_state.get("request_enabled", False),
                "show_is_monitored": show_state.get("is_monitored", False),
            }
        elif show:
            # Fallback to local only if no TMDB key
            return {
                "season_number": season_number,
                "name": f"Season {season_number}",
                "episodes": [media_presentation.format_media(ep) for ep in local_episodes],
                "show": format_show(show),
            }
        else:
            raise HTTPException(status_code=404, detail="Show not found")
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Season not found: {e}")

async def get_episode_detail(
    series_tmdb_id: int,
    season_number: int,
    episode_number: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    if not settings_store.check_tmdb_key(api_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    metadata_lang = await get_user_metadata_language(db, effective_user_id)

    try:
        import asyncio

        show_result = await db.execute(
            select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
        )
        show = show_result.scalar_one_or_none()

        # Under a non-aired order the URL carries *display* numbers; translate to
        # the canonical (season, episode) everything downstream keys on, and keep
        # the display numbers to overlay on the response.
        order_pref_row = await get_episode_order(db, effective_user_id, series_tmdb_id)
        order_key = normalize_order_key(order_pref_row.episode_order if order_pref_row else None)
        display_season, display_episode = season_number, episode_number
        if not is_aired_order(order_key):
            canonical = await resolve_display_to_canonical(
                db, series_tmdb_id, order_key, season_number, episode_number
            )
            if canonical:
                season_number, episode_number = canonical

        if show:
            try:
                ep_data = await tmdb.get_episode(
                    series_tmdb_id, season_number, episode_number, api_key=api_key, language=metadata_lang
                )
            except Exception:
                if show.tvdb_id:
                    # TMDB doesn't have this season/episode under the numbering
                    # TVDB uses for this show (#162, #186) - the show's own TVDB
                    # match has the authoritative structure for it. But
                    # season_number/episode_number here are TMDB-style (the URL
                    # this endpoint was reached with) - they are NOT valid TVDB
                    # positions in general, so they can't be reused as-is
                    # (see #186 follow-up: doing that returned a DIFFERENT,
                    # wrong episode's metadata instead of a clear error).
                    # Translate via the same EpisodeOrderMapping table
                    # get_tvdb_show already uses for this exact purpose.
                    mapping_result = await db.execute(
                        select(EpisodeOrderMapping).where(
                            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
                            EpisodeOrderMapping.tmdb_season_number == season_number,
                            EpisodeOrderMapping.tmdb_episode_number == episode_number,
                        )
                    )
                    mapping = mapping_result.scalar_one_or_none()
                    if mapping:
                        return await get_tvdb_episode(
                            show.tvdb_id, mapping.tvdb_season_number, mapping.tvdb_episode_number, db, current_user,
                        )
                    # No mapping computed for this episode - don't guess by
                    # reusing the TMDB numbers as TVDB ones; that's how this
                    # regressed from "404" to "wrong episode's data" before.
                    # Raise Scrob's own message instead of falling through to
                    # the bare `raise` below, which would surface TMDB's raw
                    # API error (including its URL) to the client verbatim.
                    raise HTTPException(
                        status_code=404,
                        detail="This episode isn't available under TMDB's numbering, and no TVDB "
                        "episode mapping has been computed for this show yet. Try Refresh Metadata "
                        "on the show page, or switch this show to TVDB numbering.",
                    )
                raise
            show_info = format_show(show)
        else:
            ep_data, show_tmdb = await asyncio.gather(
                tmdb.get_episode(
                    series_tmdb_id, season_number, episode_number, api_key=api_key, language=metadata_lang
                ),
                tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang),
            )
            show_info = {
                "id": None,
                "tmdb_id": series_tmdb_id,
                "title": show_tmdb.get("name"),
                "poster_path": tmdb.poster_url(show_tmdb.get("poster_path")),
                "backdrop_path": tmdb.poster_url(
                    show_tmdb.get("backdrop_path"), size="w1280"
                ),
            }

        # Check local library for this episode
        local_ep = None
        library_info = None
        if show:
            local_result = await db.execute(
                select(Media)
                .where(Media.media_type == MediaType.episode)
                .where(Media.show_id == show.id)
                .where(Media.season_number == season_number)
                .where(Media.episode_number == episode_number)
            )
            local_ep = local_result.scalars().first()

            if local_ep:
                coll_q = (
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(Collection.media_id == local_ep.id, Collection.user_id == effective_user_id)
                    # Rows from sources with no file details (Nuvio, Stremio) carry no
                    # quality at all, so keep them behind real files or the badge blanks out.
                    .order_by(CollectionFile.resolution.is_(None).asc(), CollectionFile.added_at.desc())
                )
                coll_res = await db.execute(coll_q)
                coll_file = coll_res.scalars().first()
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

        credits = ep_data.get("credits", {})
        cast = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in credits.get("cast", [])[:12]
        ]
        guest_stars = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in ep_data.get("guest_stars", [])[:6]
        ]

        # Store episode translation for library browsing
        if metadata_lang and local_ep:
            try:
                await upsert_media_translation(
                    db, local_ep.id, metadata_lang,
                    ep_data.get("name"),
                    ep_data.get("overview"),
                    None,
                    ep_data.get("still_path"),
                )
                await db.commit()
            except Exception:
                pass

        # Get all episodes in this season for navigation
        season_tmdb = await tmdb.get_season(
            series_tmdb_id, season_number, api_key=api_key, language=metadata_lang
        )
        if not is_aired_order(order_key):
            # Prev/next must walk the *display* season under a non-aired order.
            ordered_group = await _resolve_ordered_season(
                db, series_tmdb_id, order_key, display_season, api_key, metadata_lang
            )
            episodes_nav = [
                {"episode_number": ep.get("episode_number"), "title": ep.get("name")}
                for ep in (ordered_group[0]["episodes"] if ordered_group else [])
            ]
        else:
            episodes_nav = [
                {
                    "episode_number": ep.get("episode_number"),
                    "title": ep.get("name"),
                }
                for ep in season_tmdb.get("episodes", [])
            ]

        ep_tmdb_id = ep_data.get("id")
        ep_state: dict = {"tmdb_id": ep_tmdb_id, "type": "episode"}
        await media_presentation.enrich_with_state(db, effective_user_id, [ep_state])

        return {
            "id": local_ep.id if local_ep else None,
            "tmdb_id": ep_tmdb_id,
            "in_library": ep_state.get("in_library", local_ep is not None),
            "watched": ep_state.get("watched", False),
            "in_lists": ep_state.get("in_lists", []),
            "collection_pct": ep_state.get("collection_pct", 100 if local_ep else 0),
            "user_rating": ep_state.get("user_rating"),
            "play_count": ep_state.get("play_count", 0),
            "episode_order": order_key,
            "episode_number": display_episode,
            "season_number": display_season,
            "canonical_season_number": season_number,
            "canonical_episode_number": episode_number,
            "title": ep_data.get("name"),
            "overview": ep_data.get("overview"),
            "still_path": tmdb.poster_url(ep_data.get("still_path"), size="w780"),
            "air_date": ep_data.get("air_date"),
            "runtime": ep_data.get("runtime"),
            "tmdb_rating": ep_data.get("vote_average"),
            "cast": cast,
            "guest_stars": guest_stars,
            "show": show_info,
            "season": {
                "name": season_tmdb.get("name") or f"Season {display_season}",
                "season_number": display_season,
                "poster_path": tmdb.poster_url(season_tmdb.get("poster_path")),
            },
            "episodes": episodes_nav,
            "library": library_info,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Episode not found: {e}")
