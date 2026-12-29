# ruff: noqa
from ._shared import *

async def _enrich_tvdb_seasons(
    seasons: list[dict],
    mappings: list[EpisodeOrderMapping],
    *,
    tvdb_api_key: str,
    tvdb_language: str | None,
    series_tmdb_id: int | None,
    tmdb_api_key: str | None,
    metadata_language: str | None,
) -> tuple[list[dict], dict]:
    """Add translated TVDB metadata and TMDB ratings to TVDB seasons."""
    semaphore = asyncio.Semaphore(5)
    tvdb_metadata: dict[int, dict] = {}
    tmdb_show: dict = {}

    async def fetch_tvdb_season(season: dict) -> None:
        season_id = season.get("id")
        season_number = season.get("season_number")
        if season_id is None or season_number is None:
            return
        try:
            async with semaphore:
                raw = await tvdb_client.get_season(season_id, tvdb_api_key)
            tvdb_metadata[season_number] = tvdb_client.format_season(
                raw,
                language=tvdb_language,
            )
        except Exception:
            pass

    async def fetch_tmdb_show() -> None:
        nonlocal tmdb_show
        if series_tmdb_id is None or not tmdb_api_key:
            return
        try:
            tmdb_show = await tmdb.get_show(
                series_tmdb_id,
                tmdb_api_key,
                language=metadata_language,
            )
        except Exception:
            pass

    await asyncio.gather(
        *(fetch_tvdb_season(season) for season in seasons),
        fetch_tmdb_show(),
    )

    tmdb_seasons = {
        season.get("season_number"): season
        for season in (tmdb_show.get("seasons") or [])
        if season.get("season_number") is not None
    }
    mapping_counts: dict[int, dict[int, int]] = {}
    for mapping in mappings:
        if (
            mapping.tvdb_season_number is None
            or mapping.tmdb_season_number is None
        ):
            continue
        counts = mapping_counts.setdefault(mapping.tvdb_season_number, {})
        counts[mapping.tmdb_season_number] = (
            counts.get(mapping.tmdb_season_number, 0) + 1
        )

    enriched = []
    for season in seasons:
        season_number = season.get("season_number")
        tvdb_season = tvdb_metadata.get(season_number, {})
        candidates = mapping_counts.get(season_number, {})
        tmdb_season_number = (
            max(
                candidates,
                key=lambda candidate: (
                    candidates[candidate],
                    candidate == season_number,
                    -abs(candidate - season_number),
                ),
            )
            if candidates
            else season_number
        )
        tmdb_season = tmdb_seasons.get(tmdb_season_number, {})
        enriched.append({
            **season,
            "name": tvdb_season.get("name") or season.get("name"),
            "overview": (
                tvdb_season.get("overview")
                or tmdb_season.get("overview")
                or season.get("overview")
            ),
            "poster_path": (
                tvdb_season.get("poster_path")
                or season.get("poster_path")
            ),
            "air_date": (
                tvdb_season.get("air_date")
                or season.get("air_date")
                or tmdb_season.get("air_date")
            ),
            "tmdb_rating": tmdb_season.get("vote_average"),
        })
    return enriched, tmdb_show

def format_show(show: ShowModel) -> dict:
    return {
        "id": show.id,
        "tmdb_id": show.tmdb_id,
        "tvdb_id": show.tvdb_id,
        "type": "series",
        "title": show.title,
        "original_title": show.original_title,
        "overview": show.overview,
        "poster_path": show.poster_path,
        "backdrop_path": show.backdrop_path,
        "tmdb_rating": show.tmdb_rating,
        "status": show.status,
        "tagline": show.tagline,
        "first_air_date": show.first_air_date,
        "last_air_date": show.last_air_date,
        "genres": [g["name"] if isinstance(g, dict) else g for g in (show.tmdb_data or {}).get("genres", [])],
        "seasons_meta": (show.tmdb_data or {}).get("seasons", []),
        "original_language": (show.tmdb_data or {}).get("original_language"),
        "adult": (show.tmdb_data or {}).get("adult", False),
    }

async def list_shows(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
    sort: str = Query(default="title"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    genre: list[str] = Query(default=[]),
    year: list[int] = Query(default=[]),
    status: list[str] = Query(default=[]),
    watched: list[str] = Query(default=[]),
    # in_list = in|out: membership of any of the user's lists (#255;
    # season-level list items live on the same series Media row and count too).
    in_list: str | None = Query(None),
):
    offset = (page - 1) * page_size

    # A show is in the user's collection when either the series itself is
    # collected (cloud/watchlist providers) or at least one countable episode
    # is collected (media-server libraries).
    episode_show_ids = (
        select(Media.show_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.show_id.isnot(None),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .distinct()
        .subquery()
    )
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.series,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
        .subquery()
    )

    base_query = select(ShowModel).where(
        or_(
            ShowModel.id.in_(select(episode_show_ids)),
            ShowModel.tmdb_id.in_(select(direct_series_tmdb_ids)),
        )
    )
    if in_list in ("in", "out"):
        series_in_list = (
            select(ListItem.id)
            .join(UserList, UserList.id == ListItem.list_id)
            .join(Media, Media.id == ListItem.media_id)
            .where(
                UserList.user_id == current_user.id,
                Media.media_type == MediaType.series,
                Media.tmdb_id == ShowModel.tmdb_id,
            )
            .exists()
        )
        base_query = base_query.where(series_in_list if in_list == "in" else ~series_in_list)
    if genre:
        base_query = base_query.where(or_(*[
            sa_cast(ShowModel.tmdb_data["genres"], Text).contains(f'"{g}"') for g in genre
        ]))
    if year:
        base_query = base_query.where(or_(*[ShowModel.first_air_date.like(f'{y}%') for y in year]))
    if status:
        base_query = base_query.where(ShowModel.status.in_(status))
    watched_states = set(watched)
    if watched_states and watched_states != {"watched", "unwatched"}:
        # "Watched" here means the user has watched at least one episode
        # (started); "unwatched" means zero episodes watched (not started).
        # This is deliberately not "fully watched" â€” that needs per-show aired
        # counts from TMDB, which enrich_with_state only computes for the
        # current page, not the full filtered/paginated set.
        watched_show_ids = (
            select(Media.show_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed == True,
                Media.media_type == MediaType.episode,
                Media.show_id.isnot(None),
                Media.season_number.isnot(None),
                Media.season_number != 0,
            )
            .distinct()
            .subquery()
        )
        if "watched" in watched_states:
            base_query = base_query.where(ShowModel.id.in_(select(watched_show_ids)))
        else:
            base_query = base_query.where(ShowModel.id.notin_(select(watched_show_ids)))

    # Count total
    count_query = select(func.count()).select_from(base_query.subquery())
    total_result = await db.execute(count_query)
    total_count = total_result.scalar_one()
    total_pages = (total_count + page_size - 1) // page_size

    # Sort and Paginate
    if sort == "rating":
        q = base_query.order_by(ShowModel.tmdb_rating.desc().nulls_last())
    elif sort == "release_date":
        q = base_query.order_by(ShowModel.first_air_date.desc().nulls_last())
    elif sort == "created_at":
        added_at_sq = (
            select(Media.show_id.label("show_id"), Collection.added_at.label("added_at"))
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == current_user.id,
                Media.show_id.isnot(None),
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.season_number != 0,
                Media.episode_number.isnot(None),
            )
            .union_all(
                select(ShowModel.id.label("show_id"), Collection.added_at.label("added_at"))
                .select_from(Media)
                .join(Collection, Collection.media_id == Media.id)
                .join(ShowModel, ShowModel.tmdb_id == Media.tmdb_id)
                .where(
                    Collection.user_id == current_user.id,
                    Media.media_type == MediaType.series,
                    Media.tmdb_id.isnot(None),
                )
            )
            .subquery()
        )
        show_added_at_sq = (
            select(added_at_sq.c.show_id, func.max(added_at_sq.c.added_at).label("max_added_at"))
            .group_by(added_at_sq.c.show_id)
            .subquery()
        )
        q = (
            base_query
            .outerjoin(show_added_at_sq, show_added_at_sq.c.show_id == ShowModel.id)
            .order_by(show_added_at_sq.c.max_added_at.desc().nulls_last())
        )
    elif sort == "last_watched":
        last_watched_sq = (
            select(Media.show_id, func.max(WatchEvent.watched_at).label("last_watched_at"))
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == current_user.id, Media.show_id.isnot(None))
            .group_by(Media.show_id)
            .subquery()
        )
        q = (
            base_query
            .outerjoin(last_watched_sq, last_watched_sq.c.show_id == ShowModel.id)
            .order_by(last_watched_sq.c.last_watched_at.desc().nulls_last())
        )
    else:
        q = base_query.order_by(func.lower(ShowModel.title).asc())

    result = await db.execute(q.limit(page_size).offset(offset))
    results = [format_show(s) for s in result.scalars().all()]
    await media_presentation.enrich_with_state(db, current_user.id, results)
    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        show_ids = [r["id"] for r in results if r.get("id")]
        translations = await get_show_translations(db, show_ids, lang)
        apply_translations(results, translations)
    return {
        "page": page,
        "page_size": page_size,
        "total_results": total_count,
        "total_pages": total_pages,
        "results": results,
    }

async def list_show_years(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Distinct first-air-date years present in the user's show collection, for the year filter."""
    episode_show_ids = (
        select(Media.show_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.show_id.isnot(None),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .distinct()
        .subquery()
    )
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.series,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
        .subquery()
    )
    result = await db.execute(
        select(func.substr(ShowModel.first_air_date, 1, 4))
        .where(
            or_(
                ShowModel.id.in_(select(episode_show_ids)),
                ShowModel.tmdb_id.in_(select(direct_series_tmdb_ids)),
            ),
            ShowModel.first_air_date.isnot(None),
            ShowModel.first_air_date != "",
        )
        .distinct()
    )
    years = sorted(
        {int(row[0]) for row in result.all() if row[0] and row[0].isdigit()},
        reverse=True,
    )
    return {"years": years}

async def _run_episode_order_mapping(
    user_id: int,
    job_id: int,
    series_tmdb_id: int,
    order_key: str,
    order_label: str | None,
    tmdb_api_key: str,
    tvdb_api_key: str | None,
    force_refresh: bool,
) -> None:
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    # Called concurrently (up to 5 in flight) from ensure_episode_order_mapping's
    # per-episode fetch loop â€” each call gets its own short-lived session/connection
    # so concurrent progress writes never share a single AsyncSession.
    async def report_progress(done: int, total: int) -> None:
        async with async_session() as pdb:
            await pdb.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                processed_items=done, total_items=total, updated_at=func.now(),
            ))
            await pdb.commit()

    async with async_session() as db:
        try:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.running))
            await db.commit()

            show_result = await db.execute(
                select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
            )
            local_show = show_result.scalar_one_or_none()

            summary = await build_order_positions(
                db, series_tmdb_id, order_key,
                show=local_show,
                tmdb_api_key=tmdb_api_key,
                tvdb_api_key=tvdb_api_key,
                force=force_refresh,
                on_progress=report_progress,
            )

            # `build_order_positions` may have resolved and set the tvdb id on
            # local_show; pick it up for the preference row.
            tvdb_id = local_show.tvdb_id if local_show else None

            preference = await get_episode_order(db, user_id, series_tmdb_id)
            if preference:
                preference.episode_order = order_key
                preference.order_label = order_label
                preference.tvdb_id = tvdb_id
            else:
                db.add(UserShowEpisodeOrder(
                    user_id=user_id,
                    series_tmdb_id=series_tmdb_id,
                    episode_order=order_key,
                    order_label=order_label,
                    tvdb_id=tvdb_id,
                ))

            if local_show and order_key.startswith("tvdb:") and tvdb_id:
                # #162: TMDB<->TVDB positions are now known - merge any episode
                # previously tracked under the "wrong" (TVDB-native) numbering
                # into its canonical TMDB-numbered row.
                await reconcile_divergent_episode_media(db, local_show)

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.completed,
                stats={
                    "episode_order": order_key,
                    "series_tmdb_id": series_tmdb_id,
                    "tvdb_id": tvdb_id,
                    "mapping": summary,
                    "redirect": f"/show/{series_tmdb_id}",
                },
            ))
            await db.commit()
        except Exception as exc:
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.failed, error_message=str(exc)[:900],
            ))
            await db.commit()

async def get_episode_order_job(
    job_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    result = await db.execute(
        select(SyncJob).where(SyncJob.id == job_id, SyncJob.user_id == current_user.id)
    )
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job

async def _tvdb_season_art(
    db: AsyncSession, user_id: int, order_key: str, tvdb_id: int | None,
) -> dict[int, dict]:
    """{display_season_number: {"poster_path", "name", "air_date"}} from
    TheTVDB's own season list for a `tvdb:*` order's season type - TVDB keeps
    separate season entries (with their own artwork) per type, so a DVD or
    absolute-order season has a real poster rather than the show's. Empty
    for non-TVDB orders, no TVDB key, no TVDB id, or a failed fetch; callers
    treat it as an optional overlay."""
    if not order_key.startswith("tvdb:") or not tvdb_id:
        return {}
    tvdb_api_key = await settings_store.get_user_tvdb_key(db, user_id)
    if not tvdb_api_key:
        return {}
    try:
        raw = await tvdb_client.get_series(int(tvdb_id), tvdb_api_key)
    except Exception:
        return {}
    wanted = _tvdb_season_type(order_key)
    # TVDB fills artwork/names in on the official seasons far more often than
    # on the DVD/absolute/... entries (checked against Reacher: every official
    # season has a poster, only DVD S1 does), so each field falls back to the
    # official season with the same number before the caller falls back to
    # the show poster.
    typed: dict[int, dict] = {}
    official: dict[int, dict] = {}
    for s in raw.get("seasons") or []:
        stype = s.get("type") or {}
        if s.get("number") is None:
            continue
        entry = {
            "poster_path": tvdb_client._image_url(s.get("image")),
            "name": s.get("name"),
            "air_date": s.get("premiereDate"),
        }
        if stype.get("type") == "official":
            official[int(s["number"])] = entry
        matches = str(stype.get("id")) == wanted if wanted.isdigit() else stype.get("type") == wanted
        if matches:
            typed[int(s["number"])] = entry
    art: dict[int, dict] = {}
    for number in set(typed) | set(official):
        t = typed.get(number) or {}
        o = official.get(number) or {}
        art[number] = {k: t.get(k) or o.get(k) for k in ("poster_path", "name", "air_date")}
    return art

def _remap_show_seasons(payload: dict, by_canonical: dict, season_art: dict[int, dict] | None = None) -> None:
    """Rewrite a get_show payload's `seasons` dict and `seasons_meta` list into a
    non-aired ordering, in place. `by_canonical` maps
    (canonical_season, canonical_episode) -> ShowEpisodePosition. Episodes the
    ordering doesn't place are dropped from the season view (rare - a provider
    ordering that omits an episode). `season_art` (see _tvdb_season_art)
    supplies per-display-season poster/name/air_date; without it the show
    poster stands in."""
    from collections import defaultdict
    season_art = season_art or {}

    remapped: dict[int, list] = defaultdict(list)
    for eps in (payload.get("seasons") or {}).values():
        for ep in eps:
            pos = by_canonical.get((ep.get("season_number"), ep.get("episode_number")))
            if not pos:
                continue
            remapped[pos.display_season].append({
                **ep,
                "canonical_season_number": ep.get("season_number"),
                "canonical_episode_number": ep.get("episode_number"),
                "season_number": pos.display_season,
                "episode_number": pos.display_episode,
            })
    for lst in remapped.values():
        lst.sort(key=lambda e: e["episode_number"])
    payload["seasons"] = {f"season_{k}": v for k, v in sorted(remapped.items())}

    counts: dict[int, int] = defaultdict(int)
    for pos in by_canonical.values():
        counts[pos.display_season] += 1
    payload["seasons_meta"] = [
        {
            "season_number": ds,
            "name": (season_art.get(ds) or {}).get("name") or f"Season {ds}",
            "overview": None,
            "poster_path": (season_art.get(ds) or {}).get("poster_path") or payload.get("poster_path"),
            "episode_count": count,
            "air_date": (season_art.get(ds) or {}).get("air_date"),
        }
        for ds, count in sorted(counts.items())
    ]
    # Episode cards inside a season inherit that season's poster where the
    # aired-order view would have used the TMDB season poster.
    for ds, eps in remapped.items():
        poster = (season_art.get(ds) or {}).get("poster_path")
        if not poster:
            continue
        for ep in eps:
            if not ep.get("poster_path") or ep.get("poster_path") == payload.get("poster_path"):
                ep["poster_path"] = poster

async def _resolve_ordered_season(
    db: AsyncSession, series_tmdb_id: int, order_key: str, display_season: int,
    api_key: str, metadata_lang: str | None,
    season_art: dict[int, dict] | None = None,
) -> tuple[dict, set[tuple[int, int]]] | None:
    """For a non-aired order, build a synthetic TMDB-season payload for one
    *display* season: the ordering's episodes for that group, pulled from their
    real canonical TMDB seasons and renumbered. Returns
    `(synthetic_season_data, {(canonical_season, canonical_episode), ...})` or
    None when the order is aired / has no positions for this group yet."""
    if is_aired_order(order_key):
        return None
    _, by_display = await get_position_maps(db, series_tmdb_id, order_key)
    group = {pos for (ds, _de), pos in by_display.items() if ds == display_season}
    if not group:
        return None

    canon_seasons = sorted({pos.tmdb_season_number for pos in group})
    season_datas = await asyncio.gather(*[
        tmdb.get_season(series_tmdb_id, cs, api_key=api_key, language=metadata_lang)
        for cs in canon_seasons
    ])
    canon_ep_by_id: dict[int, dict] = {}
    header: dict = {}
    for sd in season_datas:
        header = header or sd
        for ep in sd.get("episodes", []):
            if ep.get("id") is not None:
                canon_ep_by_id[ep["id"]] = ep

    episodes = []
    for pos in sorted(group, key=lambda p: p.display_episode):
        base = canon_ep_by_id.get(pos.tmdb_episode_id)
        if not base:
            continue
        episodes.append({
            **base,
            "season_number": pos.display_season,
            "episode_number": pos.display_episode,
            "_canonical_season": pos.tmdb_season_number,
            "_canonical_episode": pos.tmdb_episode_number,
        })

    art = (season_art or {}).get(display_season) or {}
    synth = {
        "id": None,
        "name": art.get("name") or f"Season {display_season}",
        "overview": None,
        # TMDB-relative path (the header's canonical season poster) - callers
        # run it through tmdb.poster_url. poster_url is an already-absolute
        # TVDB season poster that wins over it when present.
        "poster_path": header.get("poster_path"),
        "poster_url": art.get("poster_path"),
        "backdrop_path": header.get("backdrop_path"),
        "air_date": art.get("air_date"),
        "vote_average": None,
        "episodes": episodes,
    }
    return synth, {(p.tmdb_season_number, p.tmdb_episode_number) for p in group}

async def get_episode_orders(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Every ordering offered for this show (#174) plus the user's current pick,
    for the Episode Order selector."""
    show = (await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )).scalar_one_or_none()
    tmdb_api_key, tvdb_api_key = await asyncio.gather(
        settings_store.get_user_tmdb_key(db, current_user.id),
        settings_store.get_user_tvdb_key(db, current_user.id),
    )
    orders = await list_available_orders(
        db, series_tmdb_id, show,
        tmdb_api_key if settings_store.check_tmdb_key(tmdb_api_key) else None,
        tvdb_api_key,
    )
    return {
        "orders": orders,
        "selected": await resolve_order_key(db, current_user.id, series_tmdb_id),
    }

async def set_show_episode_order(
    series_tmdb_id: int,
    body: EpisodeOrderRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    try:
        order_key = validate_episode_order(body.episode_order)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if is_aired_order(order_key):
        # Aired order needs no positions - just drop the preference row.
        preference = await get_episode_order(db, current_user.id, series_tmdb_id)
        if preference:
            await db.delete(preference)
            await db.commit()
        return {
            "episode_order": ORDER_AIRED,
            "series_tmdb_id": series_tmdb_id,
            "redirect": f"/show/{series_tmdb_id}",
        }

    tmdb_api_key, tvdb_api_key = await asyncio.gather(
        settings_store.get_user_tmdb_key(db, current_user.id),
        settings_store.get_user_tvdb_key(db, current_user.id),
    )
    if not settings_store.check_tmdb_key(tmdb_api_key):
        raise HTTPException(status_code=400, detail="TMDB API key not configured")
    if order_key.startswith("tvdb:") and not tvdb_api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    # Positions are built in the background: a tvdb:official mapping fans out one
    # TMDB request per episode and can take minutes, and even the cheap builds
    # shouldn't risk the reverse proxy's read timeout. The frontend polls the
    # job and navigates to its redirect on completion.
    job = SyncJob(
        user_id=current_user.id,
        source=CollectionSource.tmdb,
        job_type="episode_order",
        status=SyncStatus.pending,
        stats={"series_tmdb_id": series_tmdb_id, "episode_order": order_key},
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(
        _run_episode_order_mapping,
        current_user.id, job.id, series_tmdb_id, order_key, body.order_label,
        tmdb_api_key, tvdb_api_key, body.force_refresh,
    )
    return {"status": "started", "job_id": job.id}

async def get_active_episode_order_job(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Look up an in-flight TVDB mapping job for this show, if any â€” lets the
    page recover its progress after a refresh instead of losing track of it."""
    result = await db.execute(
        select(SyncJob)
        .where(
            SyncJob.user_id == current_user.id,
            SyncJob.job_type == "episode_order",
            SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]),
            SyncJob.stats["series_tmdb_id"].astext == str(series_tmdb_id),
        )
        .order_by(SyncJob.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()
