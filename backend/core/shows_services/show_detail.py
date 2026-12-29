# ruff: noqa
from ._shared import *

async def get_show(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == effective_user_id))
    _show_settings = settings_q.scalar_one_or_none()
    dropped_show_ids = set(_show_settings.dropped_shows or []) if _show_settings else set()

    # 1. Try to find locally
    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()
    order_preference = await get_episode_order(db, effective_user_id, series_tmdb_id)
    selected_episode_order = normalize_order_key(
        order_preference.episode_order if order_preference else None
    )
    selected_order_label = order_preference.order_label if order_preference else None
    order_positions_by_canonical: dict = {}
    if not is_aired_order(selected_episode_order):
        order_positions_by_canonical, _ = await get_position_maps(
            db, series_tmdb_id, selected_episode_order
        )

    if show:
        # Fetch local episodes
        episodes_result = await db.execute(
            select(Media)
            .where(Media.media_type == MediaType.episode)
            .where(Media.show_id == show.id)
            .order_by(Media.season_number.asc(), Media.episode_number.asc())
        )
        episodes = episodes_result.scalars().all()

        seasons_meta = {
            s["season_number"]: s for s in (show.tmdb_data or {}).get("seasons", [])
        }

        seasons: dict = {}
        for ep in episodes:
            s_num = ep.season_number or 0
            season_poster = (
                seasons_meta.get(s_num, {}).get("poster_path") or show.poster_path
            )
            ep_formatted = media_presentation.format_media(ep)
            ep_formatted["poster_path"] = ep.poster_path or season_poster
            seasons.setdefault(s_num, []).append(ep_formatted)

        # Fetch networks + recommendations from TMDB if key is available
        networks = []
        recommendations = []
        cast = []
        tmdb_extra: dict | None = None
        api_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
        metadata_lang = await get_user_metadata_language(db, effective_user_id)
        if settings_store.check_tmdb_key(api_key):
            await db.commit()
            try:
                tmdb_extra = await tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang)
                networks = [
                    {
                        "id": n["id"],
                        "name": n["name"],
                        "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500")
                        if n.get("logo_path")
                        else None,
                        "origin_country": n.get("origin_country"),
                    }
                    for n in tmdb_extra.get("networks", [])
                ]
                recommendations = [
                    {
                        "id": None,
                        "tmdb_id": r["id"],
                        "type": "series",
                        "title": r.get("name") or r.get("title"),
                        "original_title": r.get("original_name")
                        or r.get("original_title"),
                        "overview": r.get("overview"),
                        "poster_path": tmdb.poster_url(r.get("poster_path")),
                        "backdrop_path": tmdb.poster_url(
                            r.get("backdrop_path"), size="w1280"
                        ),
                        "release_date": r.get("first_air_date")
                        or r.get("release_date"),
                        "tmdb_rating": r.get("vote_average"),
                        "adult": r.get("adult", False),
                    }
                    for r in tmdb_extra.get("recommendations", {}).get("results", [])[
                        :12
                    ]
                ]
                await media_presentation.enrich_with_state(db, effective_user_id, recommendations)
                cast = [
                    {
                        "tmdb_id": c.get("id"),
                        "name": c.get("name"),
                        "character": c.get("character"),
                        "profile_path": tmdb.poster_url(c.get("profile_path")),
                    }
                    for c in tmdb_extra.get("credits", {}).get("cast", [])[:12]
                ]
                if metadata_lang:
                    try:
                        await upsert_show_translation(
                            db, show.id, metadata_lang,
                            tmdb_extra.get("name"),
                            tmdb_extra.get("overview"),
                            tmdb_extra.get("tagline"),
                            tmdb_extra.get("poster_path"),
                        )
                        await db.commit()
                    except Exception:
                        pass
            except Exception:
                pass

        state_item: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        # Pass last_episode_to_air from the already-fetched tmdb_extra so enrich_with_state
        # doesn't make a redundant second TMDB call for the same data.
        if tmdb_extra and tmdb_extra.get("last_episode_to_air"):
            state_item["_last_episode_to_air"] = tmdb_extra["last_episode_to_air"]
        await media_presentation.enrich_with_state(db, effective_user_id, [state_item])

        # While a rewatch is active, "watched" for this show reads from that
        # rewatch's progress instead of full history - computed once here and
        # reused below for the season stats, top-level rewatch field, and
        # (via enrich_with_state) the show's own watched/watch_pct.
        active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)

        # --- Per-season states ---
        season_states: dict = {}

        # Collected and watched episode counts per season in one query
        coll_a = aliased(Collection)
        if active_rewatch:
            watched_case = case((RewatchProgress.id.isnot(None), Media.episode_number), else_=None)
        else:
            watch_a = aliased(WatchEvent)
            watched_case = case((watch_a.id.isnot(None), Media.episode_number), else_=None)
        season_stats_query = (
            select(
                Media.season_number,
                func.count(func.distinct(
                    case((coll_a.id.isnot(None), Media.episode_number), else_=None)
                )).label("collected"),
                func.count(func.distinct(watched_case)).label("watched"),
            )
            .outerjoin(coll_a, and_(coll_a.media_id == Media.id, coll_a.user_id == effective_user_id))
        )
        if active_rewatch:
            season_stats_query = season_stats_query.outerjoin(
                RewatchProgress,
                and_(RewatchProgress.media_id == Media.id, RewatchProgress.rewatch_id == active_rewatch.id),
            )
        else:
            season_stats_query = season_stats_query.outerjoin(
                watch_a, and_(watch_a.media_id == Media.id, watch_a.user_id == effective_user_id)
            )
        season_stats_q = await db.execute(
            season_stats_query.where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.episode_number.isnot(None),
            )
            .group_by(Media.season_number)
        )
        coll_per_season: dict = {}
        watched_per_season: dict = {}
        for sn, collected, watched in season_stats_q.all():
            coll_per_season[sn] = collected
            watched_per_season[sn] = watched

        # For a non-aired order the per-canonical-season aggregates above are in
        # the wrong buckets - grab per-episode collected/watched flags so the
        # season-group states can be re-bucketed by display season below.
        ordered_ep_state: dict[tuple[int, int], tuple[int, int]] = {}
        if order_positions_by_canonical:
            _ca = aliased(Collection)
            _wa = aliased(WatchEvent)
            per_ep_rows = (await db.execute(
                select(
                    Media.season_number, Media.episode_number,
                    func.max(case((_ca.id.isnot(None), 1), else_=0)),
                    func.max(case((_wa.id.isnot(None), 1), else_=0)),
                )
                .outerjoin(_ca, and_(_ca.media_id == Media.id, _ca.user_id == effective_user_id))
                .outerjoin(_wa, and_(_wa.media_id == Media.id, _wa.user_id == effective_user_id))
                .where(
                    Media.show_id == show.id,
                    Media.media_type == MediaType.episode,
                    Media.season_number.isnot(None),
                    Media.episode_number.isnot(None),
                )
                .group_by(Media.season_number, Media.episode_number)
            )).all()
            for cs, ce, c, w in per_ep_rows:
                ordered_ep_state[(cs, ce)] = (int(c), int(w))

        # Season user ratings (stored against the show's Media row with season_number)
        show_media_q = await db.execute(
            select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
        )
        show_media = show_media_q.scalar_one_or_none()
        if show_media and not show_media.adult and (tmdb_extra or {}).get("adult", False):
            show_media.adult = True
            await db.commit()
        season_ratings: dict = {}
        if show_media:
            ratings_q = await db.execute(
                select(Rating.season_number, func.max(Rating.rating))
                .where(
                    Rating.media_id == show_media.id,
                    Rating.user_id == effective_user_id,
                    Rating.season_number.isnot(None),
                    Rating.episode_order.is_(None),
                )
                .group_by(Rating.season_number)
            )
            season_ratings = dict(ratings_q.all())

        # Season list membership (stored against the show's Media row with season_number)
        season_list_membership: dict[int, list[int]] = {}
        if show_media:
            user_lists_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
            user_list_ids = [r[0] for r in user_lists_q.all()]
            if user_list_ids:
                season_lists_q = await db.execute(
                    select(ListItem.season_number, ListItem.list_id).where(
                        ListItem.media_id == show_media.id,
                        ListItem.season_number.isnot(None),
                        ListItem.list_id.in_(user_list_ids),
                    )
                )
                for sn_, list_id in season_lists_q.all():
                    season_list_membership.setdefault(sn_, []).append(list_id)

        # Episode counts per season from stored TMDB metadata, capped at the
        # last aired episode for shows still airing.
        season_ep_counts = capped_season_episode_counts(show, tmdb_extra)

        if order_positions_by_canonical:
            # Season-group states, re-bucketed by display season from the ordering.
            from collections import defaultdict as _dd
            agg: dict[int, list[int]] = _dd(lambda: [0, 0, 0])  # [total, collected, watched]
            for (cs, ce), pos in order_positions_by_canonical.items():
                a = agg[pos.display_season]
                a[0] += 1
                c, w = ordered_ep_state.get((cs, ce), (0, 0))
                a[1] += c
                a[2] += w
            for ds, (total, collected, watched) in agg.items():
                season_states[ds] = {
                    "in_library": collected > 0,
                    "collection_pct": min(100, int((collected / total) * 100)) if total > 0 else 0,
                    "watched": watched >= total if total > 0 else False,
                    "watch_pct": min(100, int((watched / total) * 100)) if total > 0 else 0,
                    "watch_started": watched > 0,
                    "user_rating": None,
                    "in_lists": [],
                }
        else:
            # Build season states for all known seasons
            for sn in set(list(coll_per_season.keys()) + list(season_ep_counts.keys())):
                collected = coll_per_season.get(sn, 0)
                watched = watched_per_season.get(sn, 0)
                total = season_ep_counts.get(sn, 0)

                # Use distinct (season, episode) from user's collection for calculation
                # to be consistent with how total is calculated (unique episodes in season).
                season_states[sn] = {
                    "in_library": collected > 0,
                    "collection_pct": min(100, int((collected / total) * 100)) if total > 0 else 0,
                    "watched": watched >= total if total > 0 else False,
                    "watch_pct": min(100, int((watched / total) * 100)) if total > 0 else 0,
                    "watch_started": watched > 0,
                    "user_rating": season_ratings.get(sn),
                    "in_lists": season_list_membership.get(sn, []),
                }

        # Enhance seasons_meta with live TMDB data (id, rating, overview, air_date)
        tmdb_season_map: dict = {}
        if tmdb_extra:
            tmdb_season_map = {s["season_number"]: s for s in tmdb_extra.get("seasons", [])}
        base_seasons_meta = (show.tmdb_data or {}).get("seasons", [])
        enhanced_seasons_meta = [
            {
                **s,
                "tmdb_season_id": tmdb_season_map.get(s["season_number"], {}).get("id"),
                "tmdb_rating": tmdb_season_map.get(s["season_number"], {}).get("vote_average"),
                # Prefer live TMDB (translated) overview; fall back to DB value
                "overview": tmdb_season_map.get(s["season_number"], {}).get("overview") or s.get("overview"),
                "air_date": s.get("air_date") or tmdb_season_map.get(s["season_number"], {}).get("air_date"),
            }
            for s in base_seasons_meta
        ]

        where_to_watch = await media_presentation.get_where_to_watch(
            db, effective_user_id, series_tmdb_id, MediaType.series, show=show, tmdb_key=api_key
        )

        # Overlay episode translations for the seasons dict
        if metadata_lang:
            all_ep_ids = [ep["id"] for ep_list in seasons.values() for ep in ep_list if ep.get("id")]
            if all_ep_ids:
                ep_trans = await get_media_translations(db, all_ep_ids, metadata_lang)
                for ep_list in seasons.values():
                    apply_translations(ep_list, ep_trans)

        rewatch_info = None
        if active_rewatch:
            progress_ids = await get_rewatch_progress_media_ids(db, active_rewatch.id)
            rewatch_info = {
                "started_at": active_rewatch.started_at.isoformat(),
                "watched": len(progress_ids),
                "total": total_aired_episodes(show),
            }

        show_dict = format_show(show)
        if metadata_lang and tmdb_extra:
            for field, tmdb_key in [("title", "name"), ("overview", "overview"), ("tagline", "tagline")]:
                val = tmdb_extra.get(tmdb_key)
                if val:
                    show_dict[field] = val
            # Use the language-specific poster when TMDB has one - its
            # get_show(language=...) already returns the localized poster if it
            # exists, or the default otherwise, so this only changes anything
            # when a translated poster is actually available (#235 follow-up).
            tmdb_poster = tmdb_extra.get("poster_path")
            if tmdb_poster:
                show_dict["poster_path"] = tmdb.poster_url(tmdb_poster)

        show_payload = {
            **show_dict,
            "episode_order": selected_episode_order,
            "episode_order_label": selected_order_label,
            "tvdb_id": (
                (order_preference.tvdb_id if order_preference else None)
                or show.tvdb_id
                or (tmdb_extra or show.tmdb_data or {}).get("external_ids", {}).get("tvdb_id")
            ),
            "seasons_meta": enhanced_seasons_meta,
            "original_language": (show.tmdb_data or {}).get("original_language") or (tmdb_extra or {}).get("original_language"),
            "age_rating": media_presentation._extract_show_content_rating(tmdb_extra) if tmdb_extra else None,
            "imdb_id": (tmdb_extra or show.tmdb_data or {}).get("external_ids", {}).get("imdb_id"),
            "adult": (tmdb_extra or show.tmdb_data or {}).get("adult", False),
            "in_library": state_item.get("collection_pct", 0) > 0 if state_item else False,
            "watched": state_item.get("watched", False) if state_item else False,
            "rewatch": rewatch_info,
            "dropped": show.id in dropped_show_ids,
            "in_lists": state_item.get("in_lists", []),
            "collection_pct": state_item.get("collection_pct", 0),
            "watch_pct": state_item.get("watch_pct", 0),
            "watch_started": state_item.get("watch_started", False),
            "is_monitored": state_item.get("is_monitored", False),
            "request_enabled": state_item.get("request_enabled", False),
            "request_status": state_item.get("request_status"),
            "user_rating": state_item.get("user_rating"),
            "season_states": season_states,
            "seasons": {f"season_{k}": v for k, v in sorted(seasons.items())},
            "created_by": [
                {"tmdb_id": c["id"], "name": c["name"]}
                for c in (tmdb_extra or show.tmdb_data or {}).get("created_by", [])
            ],
            "cast": cast,
            "networks": networks,
            "where_to_watch": where_to_watch,
        }
        if order_positions_by_canonical:
            season_art = await _tvdb_season_art(
                db, effective_user_id, selected_episode_order, show_payload.get("tvdb_id"),
            )
            _remap_show_seasons(show_payload, order_positions_by_canonical, season_art)
        return show_payload

    # 2. If not local, fetch from TMDB - pass the viewer's metadata language so
    # list-only / non-library shows are translated too (in-library shows use the
    # stored ShowTranslation instead; see the `if show:` branch above). #235.
    api_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    if not settings_store.check_tmdb_key(api_key):
        raise HTTPException(
            status_code=404, detail="Show not found and TMDB key not configured"
        )

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    await db.commit()
    try:
        data = await tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang)

        cast = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in data.get("credits", {}).get("cast", [])[:12]
        ]

        networks = [
            {
                "id": n["id"],
                "name": n["name"],
                "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500")
                if n.get("logo_path")
                else None,
                "origin_country": n.get("origin_country"),
            }
            for n in data.get("networks", [])
        ]

        state_item_tmdb: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        await media_presentation.enrich_with_state(db, effective_user_id, [state_item_tmdb])

        where_to_watch = await media_presentation.get_where_to_watch(
            db, effective_user_id, series_tmdb_id, MediaType.series, tmdb_key=api_key
        )

        # This branch has no local Show row, so none of the watched/collection
        # per-season stats above are available - but season list membership only
        # needs the show's Media row (independent of the local Show table), so it
        # can still be populated here rather than left as an empty season_states.
        season_list_membership: dict[int, list[int]] = {}
        show_media_q = await db.execute(
            select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
        )
        show_media = show_media_q.scalar_one_or_none()
        if show_media:
            user_lists_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
            user_list_ids = [r[0] for r in user_lists_q.all()]
            if user_list_ids:
                season_lists_q = await db.execute(
                    select(ListItem.season_number, ListItem.list_id).where(
                        ListItem.media_id == show_media.id,
                        ListItem.season_number.isnot(None),
                        ListItem.list_id.in_(user_list_ids),
                    )
                )
                for sn_, list_id in season_lists_q.all():
                    season_list_membership.setdefault(sn_, []).append(list_id)
        season_states_tmdb = {
            s["season_number"]: {
                "in_library": False,
                "collection_pct": 0,
                "watched": False,
                "watch_pct": 0,
                "watch_started": False,
                "user_rating": None,
                "in_lists": season_list_membership.get(s["season_number"], []),
            }
            for s in data.get("seasons", [])
        }

        tmdb_show_payload = {
            "id": None,
            "tmdb_id": series_tmdb_id,
            "episode_order": selected_episode_order,
            "episode_order_label": selected_order_label,
            "tvdb_id": (
                (order_preference.tvdb_id if order_preference else None)
                or data.get("external_ids", {}).get("tvdb_id")
            ),
            "title": data.get("name"),
            "original_title": data.get("original_name"),
            "overview": data.get("overview"),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(data.get("backdrop_path"), size="w1280"),
            "tmdb_rating": data.get("vote_average"),
            "status": data.get("status"),
            "tagline": data.get("tagline"),
            "first_air_date": data.get("first_air_date"),
            "last_air_date": data.get("last_air_date"),
            "genres": [g["name"] for g in data.get("genres", [])],
            "original_language": data.get("original_language"),
            "age_rating": media_presentation._extract_show_content_rating(data),
            "imdb_id": data.get("external_ids", {}).get("imdb_id"),
            "adult": data.get("adult", False),
            "in_library": state_item_tmdb.get("collection_pct", 0) > 0,
            "watched": state_item_tmdb.get("watched", False),
            "in_lists": state_item_tmdb.get("in_lists", []),
            "collection_pct": state_item_tmdb.get("collection_pct", 0),
            "is_monitored": state_item_tmdb.get("is_monitored", False),
            "request_enabled": state_item_tmdb.get("request_enabled", False),
            "request_status": state_item_tmdb.get("request_status"),
            "user_rating": state_item_tmdb.get("user_rating"),
            "created_by": [
                {"tmdb_id": c["id"], "name": c["name"]}
                for c in data.get("created_by", [])
            ],
            "cast": cast,
            "networks": networks,
            "seasons_meta": [
                {
                    "season_number": s["season_number"],
                    "poster_path": tmdb.poster_url(s.get("poster_path")),
                    "episode_count": s["episode_count"],
                    "name": s["name"],
                    "air_date": s.get("air_date"),
                    "overview": s.get("overview"),
                    "tmdb_rating": s.get("vote_average"),
                }
                for s in data.get("seasons", [])
            ],
            "seasons": {},
            "season_states": season_states_tmdb,
            "where_to_watch": where_to_watch,
        }
        if order_positions_by_canonical:
            season_art = await _tvdb_season_art(
                db, effective_user_id, selected_episode_order,
                (data.get("external_ids") or {}).get("tvdb_id"),
            )
            _remap_show_seasons(tmdb_show_payload, order_positions_by_canonical, season_art)
        return tmdb_show_payload
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"TMDB Show not found: {e}")

async def get_show_recommendations(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Fetch series recommendations from TMDB and enrich with state."""
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    if not settings_store.check_tmdb_key(tmdb_key):
        return {"results": []}

    try:
        data = await tmdb.get_show(series_tmdb_id, api_key=tmdb_key)
        recs_raw = data.get("recommendations", {}).get("results", [])[:12]
        recommendations = [
            {
                "id": None,
                "tmdb_id": r["id"],
                "type": "series",
                "title": r.get("name") or r.get("title"),
                "original_title": r.get("original_name") or r.get("original_title"),
                "overview": r.get("overview"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("first_air_date") or r.get("release_date"),
                "tmdb_rating": r.get("vote_average"),
            }
            for r in recs_raw
        ]
        await media_presentation.enrich_with_state(db, effective_user_id, recommendations)
        return {"results": recommendations}
    except Exception:
        return {"results": []}
