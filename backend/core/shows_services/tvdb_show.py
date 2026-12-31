# ruff: noqa
from ._shared import *

async def tvdb_redirect_target(
    tvdb_id: int,
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    current_user: Annotated[User | None, Depends(get_current_user_or_api_key)],
    response: Response,
) -> dict[str, str | int | None]:
    raw, _, _, tvdb_lang, _ = await _load_tvdb_show(tvdb_id, db, current_user)
    response.headers['Cache-Control'] = 'private, no-store'
    return tvdb_client.format_series_redirect(raw, tvdb_lang)

async def get_tvdb_show(
    tvdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    raw, api_key, metadata_lang, tvdb_lang, effective_user_id = await _load_tvdb_show(tvdb_id, db, current_user)

    show_data = tvdb_client.format_series(raw, language=tvdb_lang)
    cast = tvdb_client.format_cast(raw)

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
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id
        )
    ) if series_tmdb_id else None
    mappings = list(mapping_result.scalars().all()) if mapping_result else []
    tmdb_api_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    show_data["seasons"], tmdb_show = await _enrich_tvdb_seasons(
        show_data["seasons"],
        mappings,
        tvdb_api_key=api_key,
        tvdb_language=tvdb_lang,
        series_tmdb_id=series_tmdb_id,
        tmdb_api_key=tmdb_api_key,
        metadata_language=metadata_lang,
    )
    mapping_by_tmdb = {
        (mapping.tmdb_season_number, mapping.tmdb_episode_number): mapping
        for mapping in mappings
    }

    collected_positions: dict[int, set[int]] = {}
    watched_positions: dict[int, set[int]] = {}
    season_ratings: dict[int, float] = {}
    season_list_membership: dict[int, list[int]] = {}
    if show:
        local_eps_result = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
            )
        )
        local_eps = list(local_eps_result.scalars().all())
        local_media_ids = [episode.id for episode in local_eps]
        collected_ids: set[int] = set()
        watched_ids: set[int] = set()
        if local_media_ids:
            collected_result = await db.execute(
                select(Collection.media_id).where(
                    Collection.user_id == effective_user_id,
                    Collection.media_id.in_(local_media_ids),
                )
            )
            collected_ids = {row[0] for row in collected_result.all()}

            active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
            if active_rewatch:
                watched_result = await db.execute(
                    select(RewatchProgress.media_id).where(
                        RewatchProgress.rewatch_id == active_rewatch.id,
                        RewatchProgress.media_id.in_(local_media_ids),
                    )
                )
            else:
                watched_result = await db.execute(
                    select(WatchEvent.media_id).where(
                        WatchEvent.user_id == effective_user_id,
                        WatchEvent.media_id.in_(local_media_ids),
                    )
                )
            watched_ids = {row[0] for row in watched_result.all()}

        for episode in local_eps:
            mapping = mapping_by_tmdb.get(
                (episode.season_number, episode.episode_number)
            )
            if mapping:
                target_season = mapping.tvdb_season_number
                target_episode = mapping.tvdb_episode_number
            else:
                # No mapping for this specific episode â€” fall back to its own
                # TMDB position rather than dropping it from the counts entirely.
                target_season = episode.season_number
                target_episode = episode.episode_number
            if target_season is None or target_episode is None:
                continue
            if episode.id in collected_ids:
                collected_positions.setdefault(target_season, set()).add(target_episode)
            if episode.id in watched_ids:
                watched_positions.setdefault(target_season, set()).add(target_episode)

        if series_tmdb_id:
            show_media_result = await db.execute(
                select(Media).where(
                    Media.tmdb_id == series_tmdb_id,
                    Media.media_type == MediaType.series,
                )
            )
            show_media = show_media_result.scalar_one_or_none()
            if show_media:
                rating_result = await db.execute(
                    select(Rating.season_number, Rating.rating).where(
                        Rating.user_id == effective_user_id,
                        Rating.media_id == show_media.id,
                        Rating.episode_order == "tvdb",
                        Rating.season_number.isnot(None),
                    )
                )
                season_ratings = dict(rating_result.all())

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

    season_states: dict = {}
    season_ep_counts = {
        season["season_number"]: season.get("episode_count", 0)
        for season in show_data["seasons"]
    }
    for season_number_value in set(
        list(season_ep_counts)
        + list(collected_positions)
        + list(watched_positions)
    ):
        collected = len(collected_positions.get(season_number_value, set()))
        watched = len(watched_positions.get(season_number_value, set()))
        total = season_ep_counts.get(season_number_value, 0)
        effective_total = total if total > 0 else collected
        season_states[season_number_value] = {
            "in_library": collected > 0,
            "collection_pct": min(100, int((collected / effective_total) * 100)) if effective_total > 0 else 0,
            "watched": watched >= effective_total if effective_total > 0 else False,
            "watch_pct": min(100, int((watched / effective_total) * 100)) if effective_total > 0 else 0,
            "watch_started": watched > 0,
            "user_rating": season_ratings.get(season_number_value),
            "in_lists": season_list_membership.get(season_number_value, []),
        }

    in_library = bool(season_states and any(v["in_library"] for v in season_states.values()))

    # Derive overall watched / collection_pct from season states (skip season 0 specials)
    lib_seasons = [v for sn, v in season_states.items() if sn != 0 and v["in_library"]]
    watched_overall = bool(lib_seasons) and all(v["watched"] for v in lib_seasons)
    total_pct = sum(v["collection_pct"] for sn, v in season_states.items() if sn != 0)
    non_special_seasons = len([sn for sn in season_states if sn != 0])
    collection_pct = int(total_pct / non_special_seasons) if non_special_seasons else 0
    total_watch_pct = sum(v["watch_pct"] for sn, v in season_states.items() if sn != 0)
    watch_pct = int(total_watch_pct / non_special_seasons) if non_special_seasons else 0
    watch_started = any(v["watch_started"] for sn, v in season_states.items() if sn != 0)

    # Sonarr state
    gs = await settings_store.get_global_settings(db)
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == effective_user_id))
    settings = settings_q.scalar_one_or_none()
    sonarr_cfg = arr_settings._effective_sonarr(settings, gs)
    is_monitored = False
    request_enabled = sonarr_cfg is not None
    if sonarr_cfg:
        try:
            import httpx as _httpx
            url = sonarr_cfg.sonarr_url.rstrip("/")
            async with _httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(
                    f"{url}/api/v3/series/lookup",
                    params={"apiKey": sonarr_cfg.sonarr_token, "term": f"tvdb:{tvdb_id}"},
                )
                if res.status_code == 200:
                    for entry in res.json():
                        if entry.get("id"):
                            is_monitored = True
                            break
        except Exception:
            pass

    where_to_watch = (
        await media_presentation.get_where_to_watch(
            db,
            effective_user_id,
            series_tmdb_id,
            MediaType.series,
            show=show,
        )
        if show and series_tmdb_id
        else []
    )

    # Prefer TMDB's networks - they carry the id + logo the /network/{id} link
    # needs, and a TVDB-ordered show still has a TMDB counterpart here whenever
    # tmdb_id_cross is set. TVDB's own network list (name only, often empty) is
    # just the fallback for a show with no TMDB presence at all.
    if tmdb_show.get("networks"):
        networks = [
            {
                "id": n["id"],
                "name": n["name"],
                "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500") if n.get("logo_path") else None,
                "origin_country": n.get("origin_country"),
            }
            for n in tmdb_show["networks"]
        ]
    else:
        networks = [{"id": None, "name": n.get("name"), "logo_path": None, "origin_country": None}
                    for n in (raw.get("networks") or []) if n.get("name")]

    rewatch_info = None
    if show:
        active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
        if active_rewatch:
            progress_ids = await get_rewatch_progress_media_ids(db, active_rewatch.id)
            rewatch_info = {
                "started_at": active_rewatch.started_at.isoformat(),
                "watched": len(progress_ids),
                "total": total_aired_episodes(show),
            }

    # Same pattern as get_tvdb_episode - this was previously hardcoded to [],
    # so a TVDB-ordered show's own page never reflected list membership even
    # though adding/removing worked correctly against series_tmdb_id underneath.
    in_lists: list = []
    if series_tmdb_id:
        show_state: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        await media_presentation.enrich_with_state(db, effective_user_id, [show_state])
        in_lists = show_state.get("in_lists", [])

    return {
        **show_data,
        "id": show.id if show else None,
        "tmdb_id": series_tmdb_id,
        "type": "series",
        "tagline": None,
        "tmdb_rating": tmdb_show.get("vote_average"),
        "imdb_id": show_data.get("imdb_id"),
        "tmdb_id_cross": show_data.get("tmdb_id_cross"),
        "episode_order": "tvdb",
        "adult": False,
        "in_library": in_library,
        "watched": watched_overall,
        "rewatch": rewatch_info,
        "dropped": bool(show and settings and show.id in set(settings.dropped_shows or [])),
        "in_lists": in_lists,
        "collection_pct": collection_pct,
        "watch_pct": watch_pct,
        "watch_started": watch_started,
        "is_monitored": is_monitored,
        "request_enabled": request_enabled,
        "request_status": None,
        "user_rating": None,
        "season_states": season_states,
        "seasons": {},
        "seasons_meta": show_data["seasons"],
        "cast": cast,
        "networks": networks,
        "where_to_watch": where_to_watch,
    }
