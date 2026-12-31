# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

def _format_media_item(media: Media) -> dict:
    data = {
        "id": media.id,
        "tmdb_id": media.tmdb_id, "tvdb_id": media.tvdb_id, "imdb_id": media.imdb_id,
        "type": media.media_type,
        "title": media.title,
        "overview": media.overview,
        "poster_path": media.poster_path,
        "backdrop_path": media.backdrop_path,
        "release_date": media.release_date,
        "tmdb_rating": media.tmdb_rating,
        "season_number": media.season_number,
        "episode_number": media.episode_number,
        "runtime": _effective_runtime(media),
        "genres": (media.tmdb_data or {}).get("genres", []),
        "library": None,
        "in_library": False,
        "show_id": media.show_id,
        "tvdb_sourced": is_unmapped_tvdb_episode(media),
    }
    if media.media_type == MediaType.episode and media.show:
        data["show_title"] = media.show.title
        data["show_poster_path"] = media.show.poster_path
        data["show_backdrop_path"] = media.show.backdrop_path
        data["show_tmdb_id"] = media.show.tmdb_id
        data["show_tvdb_id"] = media.show.tvdb_id
    return data

def _next_up_needs_live_fetch(show, today: date, now: datetime) -> bool:
    """Whether get_next_up's missing-episode fallback must ask TMDB about this
    show, or can answer from the tmdb_data snapshot on the Show row (#332).

    The per-request question is only "has an episode appeared after the user's
    furthest-watched position?" - and the snapshot already knows when that
    can't have happened:
      - a finished show can't gain episodes (revivals flip its status via the
        daily sweep, #307);
      - a still-running show announces its next episode's air date ahead of
        time (next_episode_to_air) - until that date arrives, nothing new can
        have aired;
      - a snapshot refreshed within ~a day with no scheduled next episode
        means TMDB had nothing new either.
    Everything else - a next episode whose air date has arrived, or a
    never-written or stale snapshot - gets a live fetch, so unlike #287 a
    snapshot can never go permanently stale: it is refreshed by the daily
    sweep, and re-fetched here the moment it's overdue.
    """
    if not show or not show.tmdb_id:
        # No TMDB identity - there's nothing to fetch (unchanged behavior:
        # unmapped-TVDB shows get their episodes from TVDB sync, not here).
        return False
    data = show.tmdb_data or {}
    if data.get("source") == "tvdb":
        # TVDB-sourced snapshot: its season layout is TVDB-shaped (#335) and
        # must never be fetched-over / rewritten with TMDB-shaped data here.
        return False
    if (show.status or "") in FINAL_STATUSES:
        # A finished show's season list can't change. "seasons" missing
        # entirely means some path set the status without ever storing a
        # snapshot - fetch once to build it.
        return "seasons" not in data
    next_air = (data.get("next_episode_to_air") or {}).get("air_date")
    if next_air and next_air <= today.isoformat():
        return True
    refreshed_at = data.get("refreshed_at")
    if not refreshed_at:
        return True
    try:
        refreshed = datetime.fromisoformat(refreshed_at)
    except (TypeError, ValueError):
        return True
    if refreshed.tzinfo is None:
        refreshed = refreshed.replace(tzinfo=timezone.utc)
    return now - refreshed > _NEXT_UP_SNAPSHOT_MAX_AGE

def _compute_next_episode(seasons: list[dict], season: int, episode: int) -> tuple[int, int] | None:
    """Given a show's TMDB season metadata and the last-watched (season, episode),
    returns the next (season, episode), or None if the show has no more aired/
    known episodes after it. Specials (season 0) are never returned."""
    real_seasons = sorted(
        (s for s in seasons if s.get("season_number", 0) > 0),
        key=lambda s: s["season_number"],
    )
    current_season = next((s for s in real_seasons if s["season_number"] == season), None)
    if current_season and episode < current_season.get("episode_count", 0):
        return season, episode + 1
    upcoming = next(
        (s for s in real_seasons if s["season_number"] > season and s.get("episode_count", 0) > 0),
        None,
    )
    if upcoming:
        return upcoming["season_number"], 1
    return None

def _group_last_watched(
    rows: list[tuple[int, int, int, datetime | None]],
) -> tuple[dict[int, tuple[int, int]], dict[int, datetime]]:
    """Reduce next-up candidate rows (ordered by show, season desc, episode desc)
    to each show's furthest-watched (season, episode) and its most recent
    watched_at. watched_at may be NULL (e.g. imported history with no date), so
    a show with no timestamped watch simply gets no last_watched_at entry."""
    last_per_show: dict[int, tuple[int, int]] = {}
    last_watched_at: dict[int, datetime] = {}
    for show_id, season, episode, watched_at in rows:
        if season is None or episode is None:
            # Faulty history entry with an unknown season/episode (e.g. a
            # pre-fix scrobble that lost season 0) - skip it rather than let
            # it corrupt this show's position or crash the fallback lookup
            # below, which assumes season/episode are always ints.
            continue
        if show_id not in last_per_show:
            last_per_show[show_id] = (season, episode)
        if watched_at and (show_id not in last_watched_at or watched_at > last_watched_at[show_id]):
            last_watched_at[show_id] = watched_at
    return last_per_show, last_watched_at

def _has_aired(release_date: str | None, today: date) -> bool:
    """True if release_date (ISO 8601, e.g. from TMDB air_date) is on or before
    today, or unknown. ISO 8601 strings sort lexicographically the same as their
    dates, so a plain string comparison is safe here.

    Used for episodes already confirmed to exist (they're in a season's own
    episode list, e.g. the bulk mark-season/show-watched loops) - there, an
    unknown date is a metadata gap, not a sign the episode isn't real yet, so
    it's treated as aired rather than hidden. See _has_confirmed_air_date for
    the opposite case."""
    return not release_date or release_date <= today.isoformat()

def _has_confirmed_air_date(release_date: str | None, today: date) -> bool:
    """True only if release_date is set AND on or before today.

    Used for Next Up specifically (issue #111): the suggested "next" episode
    is often a placeholder TMDB has pre-created for a renewed show before an
    air date is announced. Unlike _has_aired's callers, there's no other
    confirmation this episode actually exists yet, so an unknown date must
    NOT be treated as "aired" here - that would suggest watching something
    that may not even be out."""
    return bool(release_date) and release_date <= today.isoformat()

class _NextUpEpisodeNotOnTmdb(Exception):
    """Internal signal to roll back a speculative next-up episode row when TMDB
    doesn't actually have it — not a real error, never raised past get_next_up."""

def _progress_percentages(
    season_ep_counts: dict[int, int],
    watched_per_season: dict[int, int],
    collected_per_season: dict[int, int],
) -> dict | None:
    """Watched / collected episode counts and percentages for one show's
    Progress row (#374). season_ep_counts is capped_season_episode_counts
    output; per-season counts are themselves capped at that so a provider
    numbering mismatch (more local rows than TMDB says a season has) can't
    push a percentage past 100. Specials (season 0) are excluded, matching
    total_aired_episodes. Returns None for a show with no usable season
    metadata at all - a "0 / 0" row is just noise.
    """
    total = sum(cnt for sn, cnt in season_ep_counts.items() if sn != 0)
    if total == 0:
        return None
    watched = sum(
        min(watched_per_season.get(sn, 0), cnt)
        for sn, cnt in season_ep_counts.items() if sn != 0
    )
    collected = sum(
        min(collected_per_season.get(sn, 0), cnt)
        for sn, cnt in season_ep_counts.items() if sn != 0
    )
    return {
        "episodes_total": total,
        "episodes_watched": watched,
        "episodes_collected": collected,
        "watch_pct": min(100, round(watched / total * 100)),
        "collection_pct": min(100, round(collected / total * 100)),
    }

def _remaining_episode_stats(
    season_ep_counts: dict[int, int],
    watched_per_season: dict[int, int],
    avg_runtime: float | None,
) -> dict | None:
    """episodes_left / remaining_runtime for one show's Next Up card (#170).

    season_ep_counts is capped_season_episode_counts output (released episodes
    per season); watched counts are capped per season so provider numbering
    mismatches (more local watched rows than TMDB says a season has) can't push
    the remainder negative. Specials (season 0) are excluded, matching
    total_aired_episodes. The caller only asks about shows that have an aired
    unwatched episode, so the count is clamped to at least 1 even when stale
    TMDB season data hasn't caught up with the episode that just aired.
    """
    total_aired = sum(v for sn, v in season_ep_counts.items() if sn != 0)
    if not total_aired:
        return None
    watched_aired = sum(
        min(watched_per_season.get(sn, 0), cnt)
        for sn, cnt in season_ep_counts.items()
        if sn != 0
    )
    episodes_left = max(total_aired - watched_aired, 1)
    remaining_runtime = int(round(episodes_left * float(avg_runtime))) if avg_runtime else None
    return {"episodes_left": episodes_left, "remaining_runtime": remaining_runtime}

async def _next_up_remaining_stats(
    db: AsyncSession,
    user_id: int,
    next_up_media: list[Media],
    active_rewatch_by_show: dict[int, ShowRewatch],
) -> dict[int, dict]:
    """Batched per-show remaining-episode estimates for the Next Up items (#170).

    Watched counts follow the show detail page's definition (any WatchEvent for
    the episode, or RewatchProgress on the active rewatch) so the numbers agree
    with the watch percentages shown there. Runtime is estimated from the
    average effective runtime of the show's local episode rows, falling back to
    TMDB's episode_run_time; None when neither is known.
    """
    shows_by_id = {m.show_id: m.show for m in next_up_media if m.show_id and m.show}
    if not shows_by_id:
        return {}

    # Grouped by show_id up front so the per-show lookup below is a single dict
    # access instead of a full-dict filter repeated once per show.
    watched_per_by_show: dict[int, dict[int, int]] = {}
    non_rewatch_ids = [sid for sid in shows_by_id if sid not in active_rewatch_by_show]
    if non_rewatch_ids:
        watch_a = aliased(WatchEvent)
        rows = await db.execute(
            select(
                Media.show_id,
                Media.season_number,
                func.count(func.distinct(
                    case((watch_a.id.isnot(None), Media.episode_number), else_=None)
                )),
            )
            .outerjoin(watch_a, and_(watch_a.media_id == Media.id, watch_a.user_id == user_id))
            .where(
                Media.show_id.in_(non_rewatch_ids),
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.episode_number.isnot(None),
            )
            .group_by(Media.show_id, Media.season_number)
        )
        for sid, sn, cnt in rows.all():
            watched_per_by_show.setdefault(sid, {})[sn] = cnt

    rewatch_show_ids = [sid for sid in shows_by_id if sid in active_rewatch_by_show]
    if rewatch_show_ids:
        rewatch_ids = [active_rewatch_by_show[sid].id for sid in rewatch_show_ids]
        rows = await db.execute(
            select(Media.show_id, Media.season_number, func.count(func.distinct(Media.episode_number)))
            .select_from(RewatchProgress)
            .join(Media, Media.id == RewatchProgress.media_id)
            .where(
                RewatchProgress.rewatch_id.in_(rewatch_ids),
                Media.show_id.in_(rewatch_show_ids),
                Media.season_number.isnot(None),
                Media.episode_number.isnot(None),
            )
            .group_by(Media.show_id, Media.season_number)
        )
        for sid, sn, cnt in rows.all():
            watched_per_by_show.setdefault(sid, {})[sn] = cnt

    # Average effective runtime per show — same coalesce as profile.py's watch
    # time stats: episodes often only carry runtime in tmdb_data['runtime'].
    from sqlalchemy import Integer as SAInteger
    from sqlalchemy.types import Text as SAText

    json_runtime = func.cast(
        func.nullif(func.cast(Media.tmdb_data["runtime"], SAText), "null"),
        SAInteger,
    )
    avg_rows = await db.execute(
        select(Media.show_id, func.avg(func.coalesce(Media.runtime, json_runtime)))
        .where(
            Media.show_id.in_(list(shows_by_id)),
            Media.media_type == MediaType.episode,
        )
        .group_by(Media.show_id)
    )
    avg_by_show = {sid: float(avg) for sid, avg in avg_rows.all() if avg is not None}

    # Shows still airing whose cached metadata has no last_episode_to_air can't
    # be capped to aired episodes, so the count would include episodes that
    # haven't aired yet (#296). Fetch it live for exactly those shows: Next Up
    # is a short list, and finished shows never need it.
    needs_last_ep = [
        sid for sid, show in shows_by_id.items()
        if show.tmdb_id
        and not (show.tmdb_data or {}).get("last_episode_to_air")
        and (show.status or "") not in FINAL_STATUSES
    ]
    last_ep_by_show: dict[int, dict] = {}
    if needs_last_ep:
        tmdb_key = await settings_store.get_user_tmdb_key(db, user_id)
        if settings_store.check_tmdb_key(tmdb_key):
            # Next Up's full-page view (unlike the home widget) has no limit,
            # so needs_last_ep can be every still-airing show a user follows -
            # cap fan-out concurrency instead of firing one request per show
            # at once (same pattern as routers/calendar.py's FETCH_CONCURRENCY).
            sem = asyncio.Semaphore(8)

            async def _fetch_show_light(sid: int) -> tuple[int, dict | None]:
                async with sem:
                    try:
                        return sid, await tmdb.get_show_light(shows_by_id[sid].tmdb_id, api_key=tmdb_key)
                    except Exception:
                        return sid, None

            # Cap the whole fan-out: this only refines capped-season counts, so
            # if TMDB is slow/down we render Next Up from stored metadata rather
            # than block the home page. tmdb._get's breaker makes calls after the
            # first failure instant regardless.
            try:
                fetched_last_ep = await asyncio.wait_for(
                    asyncio.gather(*[_fetch_show_light(sid) for sid in needs_last_ep]),
                    timeout=6.0,
                )
            except (asyncio.TimeoutError, tmdb.TMDBUnavailable):
                fetched_last_ep = []
            for sid, data in fetched_last_ep:
                if data:
                    last_ep_by_show[sid] = data

    stats: dict[int, dict] = {}
    for sid, show in shows_by_id.items():
        season_counts = capped_season_episode_counts(show, last_ep_by_show.get(sid))
        avg_runtime = avg_by_show.get(sid)
        if not avg_runtime:
            run_times = (show.tmdb_data or {}).get("episode_run_time") or []
            avg_runtime = run_times[0] if run_times else None
        per_season = watched_per_by_show.get(sid, {})
        show_stats = _remaining_episode_stats(season_counts, per_season, avg_runtime)
        if show_stats:
            stats[sid] = show_stats
    return stats

@router.get("/next-up")
async def get_next_up(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
    limit: int | None = None,
    include_hidden: bool = Query(False),
):
    """Next unwatched episode for each show the user is actively watching."""
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    dropped_show_ids = set(settings.dropped_shows or []) if settings else set()

    # Shows the user is mid-rewatch on read their Next Up position from that
    # rewatch's progress instead of full history - excluded from the Step 1
    # history query below and handled separately in Step 1b, so a show
    # already fully watched (the common rewatch case) still surfaces here.
    active_rewatches_result = await db.execute(
        select(ShowRewatch).where(ShowRewatch.user_id == current_user.id)
    )
    active_rewatches = active_rewatches_result.scalars().all()
    active_rewatch_show_ids = {r.show_id for r in active_rewatches}
    active_rewatch_by_show = {r.show_id: r for r in active_rewatches}

    # Step 1: Find the last watched / significantly-viewed episode per show,
    # and the most recent watch timestamp per show for final sorting.
    watch_filters = [
        WatchEvent.user_id == current_user.id,
        Media.media_type == MediaType.episode,
        Media.show_id.isnot(None),
        or_(WatchEvent.completed == True, WatchEvent.progress_percent >= 0.5),
    ]
    if active_rewatch_show_ids:
        watch_filters.append(Media.show_id.notin_(active_rewatch_show_ids))
    result = await db.execute(
        select(Media.show_id, Media.season_number, Media.episode_number, WatchEvent.watched_at)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(*watch_filters)
        .order_by(Media.show_id, desc(Media.season_number), desc(Media.episode_number))
    )
    rows = result.all()

    # Keep only the furthest episode per show, and the most recent watched_at per show.
    last_per_show, last_watched_at = _group_last_watched(rows)

    # Step 1b: Rewatching shows - candidate position comes from that rewatch's
    # progress (furthest re-watched episode so far), defaulting to "before
    # S1E1" so a freshly-started rewatch with no progress yet still surfaces
    # the first episode instead of being skipped like a never-watched show.
    if active_rewatch_show_ids:
        progress_result = await db.execute(
            select(ShowRewatch.show_id, Media.season_number, Media.episode_number, WatchEvent.watched_at)
            .select_from(RewatchProgress)
            .join(ShowRewatch, ShowRewatch.id == RewatchProgress.rewatch_id)
            .join(Media, Media.id == RewatchProgress.media_id)
            .join(WatchEvent, WatchEvent.id == RewatchProgress.watch_event_id)
            .where(ShowRewatch.user_id == current_user.id)
            .order_by(ShowRewatch.show_id, desc(Media.season_number), desc(Media.episode_number))
        )
        progress_last_per_show, progress_last_watched_at = _group_last_watched(progress_result.all())
        for show_id in active_rewatch_show_ids:
            last_per_show[show_id] = progress_last_per_show.get(show_id, (1, 0))
            last_watched_at[show_id] = progress_last_watched_at.get(
                show_id, active_rewatch_by_show[show_id].started_at
            )

    if not last_per_show:
        return {"next_up": []}

    # Step 2: Candidate next episodes (anything after the last watched one, per show)
    show_filters = [
        and_(
            Media.show_id == show_id,
            or_(
                Media.season_number > season,
                and_(Media.season_number == season, Media.episode_number > episode),
            ),
        )
        for show_id, (season, episode) in last_per_show.items()
    ]

    candidates_result = await db.execute(
        select(Media)
        .options(selectinload(Media.show))
        .where(
            Media.media_type == MediaType.episode,
            # Exclude phantom placeholder rows (imported watch/rating history for
            # an episode number TMDB doesn't actually have, e.g. a provider
            # numbering mismatch) — they have no real metadata and would surface
            # a broken Next Up card that 404s when opened.
            Media.tmdb_id.isnot(None),
            or_(*show_filters),
        )
        .order_by(Media.show_id, Media.season_number, Media.episode_number)
    )
    candidates = candidates_result.scalars().all()

    # Take only the immediately next episode per show
    next_per_show: dict[int, Media] = {}
    for media in candidates:
        if media.show_id not in next_per_show:
            next_per_show[media.show_id] = media

    # Fallback for shows with no local row for the next episode yet — e.g. Kodi,
    # which has no library sync, only ever creates a Media row for an episode
    # once it's actually played. Compute the next episode from the show's TMDB
    # season metadata and create/enrich it on demand instead of requiring it to
    # already exist locally.
    #
    # Dropped shows are excluded from this fallback specifically (not from
    # last_per_show/next_per_show above) - the point of dropping is to stop
    # paying attention to a show, so it shouldn't cost a live TMDB fetch on
    # every Next Up load just to compute a candidate nobody will see by
    # default (#117 follow-up). A dropped show that already has a locally
    # synced next-episode row still surfaces fine under "Show hidden" below;
    # only the on-demand computation is skipped for it.
    missing_show_ids = set(last_per_show) - set(next_per_show) - dropped_show_ids
    if missing_show_ids:
        api_key = await settings_store.get_user_tmdb_key(db, current_user.id)
        if settings_store.check_tmdb_key(api_key):
            shows_result = await db.execute(select(Show).where(Show.id.in_(missing_show_ids)))
            shows_by_id = {s.id: s for s in shows_result.scalars().all()}

            # A show with no locally-synced next episode is commonly just a
            # fully-watched one, so a user with many completed shows can have
            # hundreds of these on every cold Next Up load - fetched live
            # per-request, that fan-out was the entire multi-minute cold-load
            # cost (#294, #307, #332). Only shows whose stored metadata says
            # something new could exist since it was last written are fetched
            # (see _next_up_needs_live_fetch); everything else is answered
            # from the tmdb_data snapshot, which main.py's daily metadata
            # sweep keeps at most ~a day old - so unlike #287, trusting it
            # here can't hide a newly-aired episode for good.
            fetch_today = date.today()
            fetch_now = datetime.now(timezone.utc)
            live_fetch_ids = [
                sid for sid in missing_show_ids
                if _next_up_needs_live_fetch(shows_by_id.get(sid), fetch_today, fetch_now)
            ]

            fetched_by_show: dict[int, dict] = {}
            if live_fetch_ids:
                _fetch_sem = asyncio.Semaphore(10)

                async def _fetch_show(show_id: int) -> tuple[int, dict | None]:
                    async with _fetch_sem:
                        try:
                            return show_id, await tmdb.get_show(shows_by_id[show_id].tmdb_id, api_key=api_key)
                        except Exception:
                            return show_id, None

                # Cap the whole fan-out: if TMDB is slow/down, render Next Up
                # from the stored snapshots rather than block the home page
                # (the per-show except above falls back the same way).
                try:
                    fetch_results = await asyncio.wait_for(
                        asyncio.gather(*[_fetch_show(sid) for sid in live_fetch_ids]),
                        timeout=8.0,
                    )
                except (asyncio.TimeoutError, tmdb.TMDBUnavailable):
                    fetch_results = []
                fetched_by_show = {sid: data for sid, data in fetch_results if data}


            for show_id in missing_show_ids:
                show = shows_by_id.get(show_id)
                if not show or not show.tmdb_id:
                    continue
                fresh_show_data = fetched_by_show.get(show_id)
                if fresh_show_data is not None:
                    # Persist the fresh payload (incl. next_episode_to_air and
                    # refreshed_at) so this show stops needing a live fetch on
                    # the next load - committed together with the speculative
                    # episode rows below. Safe to write: TVDB-sourced
                    # snapshots are never in live_fetch_ids (#335).
                    show_metadata.apply_show_metadata(show, fresh_show_data)
                    seasons = fresh_show_data.get("seasons", [])
                else:
                    seasons = (show.tmdb_data or {}).get("seasons", [])
                season, episode = last_per_show[show_id]
                next_ep = _compute_next_episode(seasons, season, episode)
                if next_ep is None:
                    continue
                next_season_num, next_episode_num = next_ep

                media = Media(
                    media_type=MediaType.episode,
                    title="",  # title is NOT NULL; enrich_media below fills in the
                    # real one — it now runs after the flush, not before, so this
                    # placeholder is needed for that first INSERT to succeed.
                    show_id=show.id,
                    season_number=next_season_num,
                    episode_number=next_episode_num,
                )
                # Flush inside a savepoint before enriching, not after — gives the
                # row a real id for enrich_media's own failure logging, without
                # permanently persisting a phantom episode if the TMDB lookup
                # below turns out to fail (e.g. unreleased episode, or a
                # provider numbering mismatch): the savepoint rolls the insert
                # back on that path instead of ever committing it.
                #
                # The episode's real tmdb_id isn't known until enrich_media
                # resolves it, so it can't go through create_media_safely up
                # front — flushed explicitly here instead, inside the same
                # savepoint, so a conflict with a concurrently-created row for
                # this exact episode is caught right here instead of surfacing
                # at the batched db.commit() below and crashing the endpoint.
                try:
                    async with db.begin_nested():
                        db.add(media)
                        await db.flush()

                        tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, current_user.id)
                        await enrich_media(
                            media, api_key=api_key, series_tmdb_id=show.tmdb_id,
                            tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
                        )
                        if not media.tmdb_id:
                            raise _NextUpEpisodeNotOnTmdb()
                        resolved_tmdb_id = media.tmdb_id
                        await db.flush()
                except _NextUpEpisodeNotOnTmdb:
                    continue
                except IntegrityError:
                    existing_result = await db.execute(
                        select(Media)
                        .where(Media.tmdb_id == resolved_tmdb_id, Media.media_type == MediaType.episode)
                        .order_by(Media.id)
                    )
                    media = existing_result.scalars().first()
                    if not media:
                        continue
                media.show = show
                next_per_show[show_id] = media
            await db.commit()

    if not next_per_show:
        return {"next_up": []}

    # Remove episodes the user has already (re)watched. For a rewatching show
    # this must check that rewatch's own progress, not full history - the
    # candidate episode is very likely already in history from before the
    # rewatch started, which shouldn't hide it again.
    non_rewatch_ids = [m.id for m in next_per_show.values() if m.show_id not in active_rewatch_show_ids]
    rewatch_ids = [m.id for m in next_per_show.values() if m.show_id in active_rewatch_show_ids]

    completed_ids: set[int] = set()
    if non_rewatch_ids:
        completed_result = await db.execute(
            select(WatchEvent.media_id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed == True,
                WatchEvent.media_id.in_(non_rewatch_ids),
            )
        )
        completed_ids = {row[0] for row in completed_result.all()}
    if rewatch_ids:
        rewatch_completed_result = await db.execute(
            select(RewatchProgress.media_id)
            .join(ShowRewatch, ShowRewatch.id == RewatchProgress.rewatch_id)
            .where(
                ShowRewatch.user_id == current_user.id,
                RewatchProgress.media_id.in_(rewatch_ids),
            )
        )
        completed_ids |= {row[0] for row in rewatch_completed_result.all()}

    hidden_set = set(settings.next_up_hidden_shows or []) if settings else set()

    today = date.today()
    next_up = [
        m for m in next_per_show.values()
        if m.id not in completed_ids
        and (include_hidden or (m.show_id not in hidden_set and m.show_id not in dropped_show_ids))
        # Don't surface an episode that hasn't aired yet — the immediately-next
        # episode for the show, not a later one, so we simply show nothing for
        # this show until it airs rather than skipping ahead. An episode with
        # no air date at all (a renewal placeholder TMDB hasn't dated yet) is
        # treated the same as "not aired" here, not "assume it's fine" (#111).
        and _has_confirmed_air_date(m.release_date, today)
    ]
    next_up.sort(key=lambda m: last_watched_at.get(m.show_id) or datetime.min, reverse=True)
    if limit is not None:
        next_up = next_up[:limit]

    remaining_stats = await _next_up_remaining_stats(
        db, current_user.id, next_up, active_rewatch_by_show
    )

    items = [_format_media_item(m) for m in next_up]
    for item in items:
        item["next_up_hidden"] = item.get("show_id") in hidden_set
        item["dropped"] = item.get("show_id") in dropped_show_ids
        # The show's most recent watch (or, mid-rewatch, the rewatch's own
        # progress/start time) - already computed above for the sort just
        # below, just not previously returned. Lets a client interleave this
        # feed with /continue-watching (whose items already carry a
        # comparable top-level watched_at) into one activity-sorted row, the
        # way Stremio/Nuvio-style addons do (#237).
        show_last_watched_at = last_watched_at.get(item.get("show_id"))
        item["last_watched_at"] = show_last_watched_at.isoformat() if show_last_watched_at else None
        show_stats = remaining_stats.get(item.get("show_id"))
        if show_stats:
            item["episodes_left"] = show_stats["episodes_left"]
            item["remaining_runtime"] = show_stats["remaining_runtime"]
    if items:
        await media_presentation.enrich_with_state(db, current_user.id, items)
        lang = await get_user_metadata_language(db, current_user.id)
        if lang:
            media_ids = [i["id"] for i in items if i.get("id")]
            translations = await get_media_translations(db, media_ids, lang)
            apply_translations(items, translations)

            # The featured/hero card (and every row here) displays show_title
            # - the show's own name, not this episode's - so MediaTranslation
            # alone never reaches it; that lives on the Show row's own
            # ShowTranslation instead, same split lists.py already accounts
            # for (#221). Without this, Next Up kept showing the untranslated
            # show name even once its episodes were correctly translated (#404).
            show_ids = {i["show_id"] for i in items if i.get("show_id")}
            if show_ids:
                show_translations = await get_show_translations(db, list(show_ids), lang)
                for item in items:
                    t = show_translations.get(item.get("show_id"))
                    if t and t.get("title") and item.get("show_title"):
                        item["show_title"] = t["title"]

    return {"next_up": items}

class NextUpHideRequest(BaseModel):
    show_id: int

@router.post("/next-up/hide")
async def hide_next_up_show(
    body: NextUpHideRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not settings:
        raise HTTPException(status_code=404, detail="Settings not found")
    hidden = list(settings.next_up_hidden_shows or [])
    if body.show_id not in hidden:
        hidden.append(body.show_id)
        settings.next_up_hidden_shows = hidden
        flag_modified(settings, "next_up_hidden_shows")
        await db.commit()
    return {"status": "ok"}

@router.delete("/next-up/hide")
async def unhide_next_up_show(
    show_id: int = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if settings:
        hidden = list(settings.next_up_hidden_shows or [])
        if show_id in hidden:
            hidden.remove(show_id)
            settings.next_up_hidden_shows = hidden
            flag_modified(settings, "next_up_hidden_shows")
            await db.commit()
    return {"status": "ok"}

async def _stream_next_up_refresh(user_id: int, api_key: str):
    """Newline-delimited-JSON progress stream for the Next Up "Refresh from
    TMDB" button. Re-queries TMDB (cache bypassed) for every TMDB-backed show
    the user has watch history for and rewrites its stored tmdb_data snapshot,
    so the next plain Next Up load surfaces episodes/seasons that have appeared
    since the last daily metadata sweep (main.py's _show_metadata_refresher).

    Emits, one JSON object per line:
        {"total": N}
        {"done": 1, "total": N} ... {"done": N, "total": N}
        {"done": N, "total": N, "complete": true}
    or, when there's nothing to do:
        {"total": 0, "complete": true[, "error": "no_tmdb_key"]}
    """
    if not settings_store.check_tmdb_key(api_key):
        yield json.dumps({"total": 0, "complete": True, "error": "no_tmdb_key"}) + "\n"
        return

    async with AsyncSessionLocal() as db:
        # Shows the user has actually watched an episode of, that carry a TMDB
        # identity. TVDB-sourced snapshots are excluded: their season layout is
        # TVDB-shaped (#335) and show_metadata.apply_show_metadata would clobber it.
        watched_show_ids = (
            select(Media.show_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == user_id,
                Media.media_type == MediaType.episode,
                Media.show_id.isnot(None),
            )
            .distinct()
        )
        show_rows = (await db.execute(
            select(Show).where(Show.tmdb_id.isnot(None), Show.id.in_(watched_show_ids))
        )).scalars().all()
        shows = [s for s in show_rows if (s.tmdb_data or {}).get("source") != "tvdb"]

        total = len(shows)
        yield json.dumps({"total": total}) + "\n"
        if not total:
            yield json.dumps({"done": 0, "total": 0, "complete": True}) + "\n"
            return


        sem = asyncio.Semaphore(_NEXT_UP_REFRESH_CONCURRENCY)
        queue: asyncio.Queue = asyncio.Queue()

        async def _one(show):
            async with sem:
                try:
                    # cache_ttl=None: the whole point of the button is that the
                    # cached/snapshotted data is behind, so don't reuse it.
                    data = await tmdb.get_show(show.tmdb_id, api_key=api_key, cache_ttl=None)
                    show_metadata.apply_show_metadata(show, data)
                except Exception:
                    pass
            await queue.put(1)

        tasks = [asyncio.create_task(_one(s)) for s in shows]
        done = 0
        try:
            for _ in range(total):
                await queue.get()
                done += 1
                if done % _NEXT_UP_REFRESH_COMMIT_EVERY == 0:
                    await db.commit()
                yield json.dumps({"done": done, "total": total}) + "\n"
        finally:
            # On a normal finish every task is already done and these are
            # no-ops; on a client disconnect mid-stream they stop the rest of
            # the fan-out instead of letting an abandoned request keep hammering
            # TMDB. Either way, commit what did land.
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await db.commit()

        yield json.dumps({"done": total, "total": total, "complete": True}) + "\n"

@router.post("/next-up/refresh")
async def refresh_next_up(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Streams NDJSON progress while re-checking TMDB for every show the user
    watches (see _stream_next_up_refresh). The client reloads Next Up when the
    stream completes; the refreshed snapshots are what let a previously-missing
    show surface on that reload."""
    api_key = await settings_store.get_user_tmdb_key(db, current_user.id)
    return StreamingResponse(
        _stream_next_up_refresh(current_user.id, api_key),
        media_type="application/x-ndjson",
        # Defeat proxy/buffering so progress lines arrive as they're produced.
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )

