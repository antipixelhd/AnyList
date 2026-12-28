# ruff: noqa: F401,F821
"""Media server synchronization.

This module is an implementation home. Public imports remain available from the
legacy facade for compatibility with routers, jobs, and test patch targets.
"""


from . import _shared

# Make the shared dependency namespace available while definitions load.
globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

async def run_jellyfin_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_admission.slot(user_id):
        await _run_media_browser_sync("jellyfin", user_id, job_id, movie_limit, show_limit, connection_id)


async def run_emby_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_admission.slot(user_id):
        await _run_media_browser_sync("emby", user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_media_browser_sync(provider: Literal["jellyfin", "emby"], user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    adapter, selection_model = (jellyfin, JellyfinLibrarySelection) if provider == "jellyfin" else (emby, EmbyLibrarySelection)
    provider_name = "Jellyfin" if provider == "jellyfin" else "Emby"
    source = CollectionSource(provider)
    stats = {"movies": 0, "episodes": 0, "skipped": 0, "errors": 0}
    print(f"Starting {provider_name} sync for user {user_id}, job {job_id}")
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await mark_job_running_unless_cancelled(db, job_id, processed_items=0, total_items=0):
                print(f"{provider_name} sync job {job_id} was cancelled before it started - skipping")
                return

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await settings_store.get_effective_tmdb_key(db, settings)

            # Scope the pull to the requested connection or the oldest one for this provider.
            conn_q = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == provider,
            )
            has_connection_id = bool(connection_id) if provider == "jellyfin" else connection_id is not None
            if has_connection_id:
                conn_q = conn_q.where(MediaServerConnection.id == connection_id)
            else:
                conn_q = conn_q.order_by(MediaServerConnection.id.asc()).limit(1)
            conn_result = await db.execute(conn_q)
            conn = conn_result.scalar_one_or_none()

            # Jellyfin requires metadata enrichment; Emby also supports pulls without a TMDB key.
            err = None
            if provider == "jellyfin" and (not conn or not tmdb_api_key):
                err = "Missing Jellyfin connection or TMDB API key"
            elif provider == "emby" and (not conn or not conn.url or not conn.token or not conn.server_user_id):
                err = "Missing Emby connection (URL, Token, or User ID)"
            if conn and not getattr(conn, "libraries_confirmed", True):
                err = "Save library selection before syncing this connection"
            if err:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=err))
                await db.commit()
                return

            server_url, server_token, server_user = conn.url, conn.token, conn.server_user_id
            await db.commit()  # Return the connection to the pool before the provider wait.

            print(f"  Fetching libraries from {server_url}")
            libraries = (await adapter.get_libraries(server_url, server_token, server_user)
                         if conn.sync_watched or conn.sync_ratings or getattr(conn, "sync_playback", False) else [])

            sel_result = await db.execute(
                select(selection_model).where(selection_model.connection_id == conn.id)
            )
            selected_ids = {row.library_id for row in sel_result.scalars().all()}
            await db.commit()
            if selected_ids:
                libraries = [lib for lib in libraries if lib.get("Id") in selected_ids]

            print(f"  Found {len(libraries)} libraries to sync")
            all_warnings: list[dict] = []
            total_discovered = 0
            _new_watched: set[int] = set()
            _observed_ratings: RatingChanges = {}
            _new_collected: set[int] = set()
            _push_back: dict[int, str] = {}
            _seen_collection_source_ids: set[str] = set()

            for lib in libraries:
                lib_type = (lib.get("CollectionType") or "").lower()
                lib_id = lib.get("Id")
                lib_name = lib.get("Name")
                print(f"  Processing library: {lib_name} ({lib_type})")

                if lib_type == "movies":
                    items = await adapter.get_movies(lib_id, server_url, server_token, server_user)

                    if movie_limit:
                        items = items[:movie_limit]

                    movies_without_tmdb = [
                        m for m in items
                        if not get_jellyfin_tmdb_id(m.get("ProviderIds", {}))
                        and (m.get("ProviderIds", {}).get("Imdb") or m.get("Name"))
                    ]
                    if movies_without_tmdb:
                        print(f"    Resolving {len(movies_without_tmdb)} movies via IMDb/title fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_movie_tmdb_id(m: dict) -> None:
                            async with semaphore:
                                pids = m.get("ProviderIds", {})
                                imdb_id = pids.get("Imdb") or pids.get("imdb")
                                try:
                                    tid = await tmdb.resolve_movie_id(imdb_id, m.get("Name"), year=m.get("ProductionYear"), api_key=tmdb_api_key)
                                    if tid is not None:
                                        m.setdefault("ProviderIds", {})["Tmdb"] = str(tid)
                                except Exception as e:
                                    print(f"    Could not resolve movie '{m.get('Name')}': {e}")

                        await asyncio.gather(*[resolve_movie_tmdb_id(m) for m in movies_without_tmdb])

                    total_discovered += len(items)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling movies"))
                    await db.commit()

                    w = await sync_items(items, MediaType.movie, source, db, stats, user_id, job_id, api_key=tmdb_api_key,
                        sync_collection=False, sync_playback=getattr(conn, "sync_playback", False), sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings,
                        new_watched_ids=_new_watched, observed_ratings=_observed_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        seen_source_ids=_seen_collection_source_ids)
                    all_warnings.extend(w)

                elif lib_type in ("tvshows", "tv"):
                    shows = await adapter.get_shows(lib_id, server_url, server_token, server_user)
                    if show_limit:
                        shows = shows[:show_limit]

                    series_tmdb_map = {
                        s.get("Id"): get_jellyfin_tmdb_id(s.get("ProviderIds", {}))
                        for s in shows if get_jellyfin_tmdb_id(s.get("ProviderIds", {}))
                    }

                    total_discovered += len(series_tmdb_map)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling shows"))
                    await db.commit()

                    print(f"    Mapping {len(series_tmdb_map)} shows to TMDB...")
                    show_map, show_id_to_tmdb = await sync_shows_batch(series_tmdb_map, db, api_key=tmdb_api_key)
                    unmatched_shows = [s for s in shows if str(s.get("Id")) not in show_map]
                    for s in unmatched_shows:
                        all_warnings.append({
                            "title": s.get("Name"),
                            "media_type": "series",
                            "source_id": str(s.get("Id")),
                            "reason": "Unmatched on source â€” no TMDB ID available for the series",
                        })

                    items = await adapter.get_episodes(lib_id, server_url, server_token, server_user)
                    filtered_episodes = [e for e in items if str(e.get("SeriesId")) in show_map]
                    unmatched_series_ids = {str(s.get("Id")) for s in shows if str(s.get("Id")) not in show_map}
                    unmatched_series_episodes = [e for e in items if str(e.get("SeriesId")) in unmatched_series_ids]

                    total_discovered = total_discovered - len(series_tmdb_map) + len(filtered_episodes) + len(unmatched_series_episodes)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling episodes"))
                    await db.commit()

                    w = await sync_items(
                        filtered_episodes, MediaType.episode, source,
                        db, stats, user_id, job_id, show_map,
                        api_key=tmdb_api_key, show_id_to_tmdb=show_id_to_tmdb,
                        sync_collection=False, sync_playback=getattr(conn, "sync_playback", False), sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings,
                        new_watched_ids=_new_watched, observed_ratings=_observed_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        seen_source_ids=_seen_collection_source_ids,
                    )
                    all_warnings.extend(w)

                    if unmatched_series_episodes:
                        w = await sync_items(
                            unmatched_series_episodes, MediaType.episode, source,
                            db, stats, user_id, job_id, {},
                            api_key=tmdb_api_key, show_id_to_tmdb={},
                            sync_collection=False, sync_playback=getattr(conn, "sync_playback", False), sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings,
                            new_watched_ids=_new_watched, observed_ratings=_observed_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                            seen_source_ids=_seen_collection_source_ids,
                        )
                        all_warnings.extend(w)

            if not movie_limit and not show_limit and (
                    provider in ("jellyfin", "emby") and (conn.sync_collection or getattr(conn, "sync_favorites", False))):
                from core.server_personal import pull_personal
                await pull_personal(db, conn, tmdb_api_key, stats)

            if not movie_limit and not show_limit and not stats["errors"]:
                pushed_back = await _push_watched_back_to_source(db, user_id, conn, _push_back)
                if pushed_back:
                    print(f"{provider_name} sync job {job_id}: pushed watched state for {pushed_back} newly collected item(s).")

            print(f"{provider_name} sync job {job_id} completed. Stats: {stats}")
            from core.media_server_reconciliation import reconcile_media_server_pull
            accepted_watched, accepted_ratings = await reconcile_media_server_pull(
                db, conn, stats, _new_watched, _observed_ratings,
                complete=not movie_limit and not show_limit and not stats["errors"],
            )
            all_warnings = await _stamp_matched_show_warnings(db, user_id, all_warnings)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats=stats, warnings=all_warnings or None, updated_at=func.now()))
            await db.commit()
            from core.pull_propagation import propagate_media_server_pull
            await propagate_media_server_pull(
                db, conn=conn, watched_ids=accepted_watched, ratings=accepted_ratings,
            )
            asyncio.create_task(pre_cache_all_collected_bg())
        except SyncCancelled:
            print(f"{provider_name} sync job {job_id} cancelled")
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now()))
            await db.commit()
        except Exception as e:
            print(f"{provider_name} sync job {job_id} failed: {e}")
            import traceback
            traceback.print_exc()
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()


_BACKFILL_CHUNK = 50


async def _backfill_plex_languages(user_id: int, connection_id: int, p_url: str, p_token: str, job_id: int | None = None) -> int:
    """Fetch full item detail from Plex for CollectionFiles that have no language data yet.

    Runs in its own DB session so the main sync connection is released before this
    long-running phase starts. Processes in chunks to avoid holding a transaction open
    across thousands of outbound HTTP calls.
    """
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        result = await db.execute(
            select(CollectionFile)
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .where(
                Collection.user_id == user_id,
                CollectionFile.source == CollectionSource.plex,
                CollectionFile.connection_id == connection_id,
                CollectionFile.source_id.isnot(None),
                (CollectionFile.audio_languages == None) | (CollectionFile.audio_languages.cast(JSONB) == cast([], JSONB)),
            )
        )
        files = result.scalars().all()
        if not files:
            return 0

        total = len(files)
        print(f"  Backfilling language data for {total} Plex file(s)...")

        if job_id is not None:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=0, total_items=total, current_step="Backfilling file details"))
            await db.commit()

        sem = asyncio.Semaphore(10)

        async def _fetch_quality(cf: CollectionFile) -> tuple[int, dict]:
            async with sem:
                item = await plex.get_item(p_url, p_token, cf.source_id)
                if not item:
                    return cf.id, {}
                return cf.id, plex.extract_quality(item.get("Media", []))

        done = 0
        failed = 0
        for chunk_start in range(0, total, _BACKFILL_CHUNK):
            chunk = files[chunk_start:chunk_start + _BACKFILL_CHUNK]
            cf_map = {cf.id: cf for cf in chunk}

            results = await asyncio.gather(*[_fetch_quality(cf) for cf in chunk], return_exceptions=True)

            for res in results:
                if isinstance(res, Exception):
                    failed += 1
                    logger.warning("Plex language backfill item failed: %s", res)
                    continue
                done += 1
                cf_id, quality = res
                cf = cf_map.get(cf_id)
                if cf and quality:
                    if quality.get("audio_languages"):
                        cf.audio_languages = quality["audio_languages"]
                    if quality.get("subtitle_languages"):
                        cf.subtitle_languages = quality["subtitle_languages"]

            await db.commit()

            if job_id is not None:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                await db.commit()

        if failed:
            logger.warning("Plex language backfill finished with %s/%s failed item(s)", failed, total)
        return done


PLEX_PENDING_PUSH_MAX_AGE = timedelta(hours=1)


async def _push_watched_back_to_source(
    db: AsyncSession,
    user_id: int,
    conn: MediaServerConnection,
    push_back: dict[int, str],
    *, require_success: bool = False,
) -> int:
    """Push Scrob's existing watched state to ``conn`` for items that just
    appeared in its library (#420): something marked watched in Scrob before it
    was collected would otherwise stay unwatched on the server until a full push.

    Gated on the connection's own push_watched flag, and unlike the rest of a
    pull this is the one thing it pushes back - to the very server it just
    read, and only for items that server had no watch state for. Jellyfin/Emby
    get the original watch date; Plex's /:/scrobble has no timestamp parameter,
    so it stamps its own receipt time (see PlexPendingPush). Returns how many
    pushes succeeded.
    """
    from core.sync_reconciliation import collecting
    state = collecting(user_id)
    if state:
        state.deferred_push_back.setdefault(conn.id, {}).update(push_back)
        return 0
    if not push_back or not conn.push_watched or conn.type not in ("plex", "jellyfin", "emby"):
        return 0

    from models.tracking import StreamBaseline
    baseline = await db.get(StreamBaseline, conn.id)
    if baseline is None or not baseline.approved:
        return 0


    # A combined episode file may map to several media rows. Marking it played
    # is safe only when every episode in that file has a completed watch.
    source_ids = set(push_back.values())
    by_source_id: dict[str, set[int]] = {}
    source_id_list = list(source_ids)
    for offset in range(0, len(source_id_list), _MAX_IN_PARAMS):
        rows = await db.execute(
            select(CollectionFile.source_id, Collection.media_id)
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .where(
                CollectionFile.connection_id == conn.id,
                CollectionFile.source_id.in_(source_id_list[offset : offset + _MAX_IN_PARAMS]),
            )
        )
        for source_id, media_id in rows.all():
            by_source_id.setdefault(source_id, set()).add(media_id)
    all_media_ids = {media_id for media_ids in by_source_id.values() for media_id in media_ids}
    watched_at_by_media = await db_queries.latest_watched_at(db, user_id, list(all_media_ids))
    if conn.type == 'jellyfin' and require_success:
        # Deferred delivery can be retried after some writes succeeded. The
        # original pull is fresh enough for direct delivery, not for retries.
        candidates = {sid: max((watched_at_by_media[mid] for mid in mids if watched_at_by_media[mid]), default=None)
            for sid, mids in by_source_id.items() if mids and mids.issubset(watched_at_by_media)}

        def expect_echo(sid):
            for mid in by_source_id[sid]:
                watch_echo.mark_pushed_watched(user_id, mid)

        result = await jellyfin.apply_watched_delta(conn.url, conn.token, conn.server_user_id,
            candidates, watched=True, before_write=expect_echo)
        if not all(result.values()):
            raise RuntimeError('Watched-state delivery is pending retry')
        return len(result)
    sem = asyncio.Semaphore(20)
    failures = []

    async def _push_one(source_id: str, media_ids: set[int]) -> bool:
        async with sem:
            try:
                if not media_ids or not media_ids.issubset(watched_at_by_media):
                    return False
                if conn.type == "plex":
                    ok = await outbound_sync.push_plex_watched_and_record(conn, source_id, user_id, min(media_ids))
                    if ok is False:
                        failures.append(source_id)
                    return ok
                # Registered before the call so the server's UserDataSaved echo
                # can't beat it (#247/#251).
                for media_id in media_ids:
                    watch_echo.mark_pushed_watched(user_id, media_id)
                push = jellyfin.mark_watched if conn.type == "jellyfin" else emby.mark_watched
                dates = [watched_at_by_media[media_id] for media_id in media_ids if watched_at_by_media[media_id] is not None]
                ok = await push(
                    conn.url, conn.token, conn.server_user_id, source_id,
                    played_at=max(dates) if dates else None,
                )
                if ok is False:
                    failures.append(source_id)
                return ok
            except Exception:
                failures.append(source_id)
                return False

    results = await asyncio.gather(*[_push_one(sid, mids) for sid, mids in by_source_id.items()])
    if require_success and failures:
        raise RuntimeError("Watched-state delivery is pending retry")
    return sum(1 for ok in results if ok)


PLEX_WEBHOOK_RECONCILE_WINDOW = timedelta(minutes=10)


PLEX_CONFIRMED_RECONCILE_WINDOW = timedelta(minutes=2)


_PLEX_HISTORY_CHUNK = 200


async def _backfill_plex_watch_history(
    user_id: int,
    connection_id: int,
    p_url: str,
    p_token: str,
    server_username: str | None,
    ratingkey_to_media: dict[str, int],
    job_id: int | None = None,
    window_minutes: int = 0,
) -> tuple[int, int]:
    """Import every distinct Plex play as its own WatchEvent, not just the most
    recent one â€” Plex's library-scan endpoints (get_movies/get_shows/get_episodes)
    only expose aggregate viewCount/lastViewedAt, which is why the regular
    sync_items() pass can only ever record a single WatchEvent per item
    (see GitHub #126). This uses Plex's actual per-play history endpoint instead,
    mirroring Trakt's /sync/history import.

    Every WatchEvent this function itself previously wrote has a watched_at
    computed identically from Plex's own viewedAt, so re-runs dedup those by an
    exact (media_id, watched_at) match â€” no tolerance needed, it's deterministic.
    The one non-deterministic case is a WatchEvent the real-time Plex webhook
    already wrote for this same play (see webhooks.py:_write_watch_event):
    its watched_at is this server's receipt time, not Plex's, so it can differ
    from the authoritative viewedAt here by a webhook-latency-sized gap. Those
    rows are marked provisional=True specifically so this function can find and
    correct the one that matches, instead of either exact-matching (missing it)
    or fuzzy-matching every existing play regardless of source (over-merging
    unrelated history â€” see GitHub #135's original fix attempt).

    Runs in its own DB session, same rationale as _backfill_plex_languages.
    ratingkey_to_media is built by the sync_items() calls that just ran (via
    their ratingkey_to_media_id out-param), not queried from CollectionFile â€”
    CollectionFile rows only ever exist when sync_collection is enabled, but
    watched-history sync is an independent setting, so relying on CollectionFile
    here would leave every play unmatched on a watched-only connection.

    Returns (new_events, reconciled, unmatched) for the caller to log.
    """
    from collections import defaultdict

    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        conn = await db.get(MediaServerConnection, connection_id)
        if not conn:
            return 0, 0, 0

        account_id = await plex.get_account_id(p_url, p_token, server_username) if server_username else None

        # Always a full pull, not bounded by a saved cursor - an incremental
        # cursor that advances on every run (even one that ends up matching
        # nothing, e.g. before server_username was configured correctly) can
        # permanently skip real history that was never actually imported.
        # Every previously-imported play still dedupes by exact (media_id,
        # watched_at) below, so re-scanning the full history each time is
        # safe, just not the cheapest possible option.
        history = await plex.get_history(p_url, p_token, since=None)
        history = [h for h in history if h.get("type") in ("movie", "episode")]
        if account_id is not None:
            history = [h for h in history if h.get("accountID") == account_id]
        elif len({h.get("accountID") for h in history if h.get("accountID") is not None}) > 1:
            print(
                f"  Plex history for connection {connection_id} spans multiple accounts and "
                f"no server_username is configured â€” plays from other users on this server "
                f"may be attributed to this connection. Configure a Plex username to scope this."
            )

        if not history:
            return 0, 0, 0

        if job_id is not None:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=0, total_items=len(history), current_step="Backfilling watch history"))
            await db.commit()

        we_res = await db.execute(
            select(WatchEvent.id, WatchEvent.media_id, WatchEvent.watched_at, WatchEvent.provisional)
            .where(WatchEvent.user_id == user_id)
        )
        confirmed_watched_by_media: dict[int, set[datetime]] = defaultdict(set)
        # media_id -> list of (event_id, watched_at) still awaiting reconciliation
        provisional_by_media: dict[int, list[tuple[int, datetime]]] = defaultdict(list)
        for event_id, media_id, watched_at, provisional in we_res:
            if watched_at is None:
                continue
            if provisional:
                provisional_by_media[media_id].append((event_id, watched_at))
            else:
                confirmed_watched_by_media[media_id].add(watched_at)

        # window_minutes is the user's raw configured override (0 if unset) -
        # deliberately NOT the floored effective value the general dedup
        # setting uses elsewhere (core.watch_dedup.DEFAULT_DEDUP_WINDOW_MINUTES
        # = 5), which would otherwise widen PLEX_CONFIRMED_RECONCILE_WINDOW's
        # tuned 2-minute echo check by default and reintroduce #320 (a genuine
        # distinct play a few minutes after a confirmed one wrongly suppressed
        # as an echo). An explicit override only ever widens these two
        # reconcile windows beyond their tuned defaults, never narrows them.
        user_window = timedelta(minutes=window_minutes)
        provisional_window = max(PLEX_WEBHOOK_RECONCILE_WINDOW, user_window)
        confirmed_window = max(PLEX_CONFIRMED_RECONCILE_WINDOW, user_window)

        def _closest_provisional(media_id: int, watched_at: datetime) -> tuple[int, datetime] | None:
            candidates = provisional_by_media.get(media_id) or []
            in_range = [
                c for c in candidates
                if abs((watched_at - c[1]).total_seconds()) <= provisional_window.total_seconds()
            ]
            if not in_range:
                return None
            return min(in_range, key=lambda c: abs((watched_at - c[1]).total_seconds()))

        def _has_nearby_confirmed(media_id: int, watched_at: datetime) -> bool:
            candidates = confirmed_watched_by_media.get(media_id) or set()
            return any(
                abs((watched_at - c).total_seconds()) <= confirmed_window.total_seconds()
                for c in candidates
            )

        pp_res = await db.execute(
            select(PlexPendingPush.id, PlexPendingPush.media_id, PlexPendingPush.pushed_at)
            .where(
                PlexPendingPush.user_id == user_id,
                PlexPendingPush.pushed_at >= datetime.utcnow() - PLEX_PENDING_PUSH_MAX_AGE,
            )
        )
        # media_id -> list of (pending_push_id, pushed_at) still awaiting their echo
        pending_push_by_media: dict[int, list[tuple[int, datetime]]] = defaultdict(list)
        for pp_id, media_id, pushed_at in pp_res:
            pending_push_by_media[media_id].append((pp_id, pushed_at))

        # Opportunistically clear out this user's pending-push rows that missed
        # their echo's reconcile window for good - nothing left to match them
        # against, and a rewatch of the same media later shouldn't be able to
        # accidentally match a push from long ago.
        await db.execute(
            delete(PlexPendingPush).where(
                PlexPendingPush.user_id == user_id,
                PlexPendingPush.pushed_at < datetime.utcnow() - PLEX_PENDING_PUSH_MAX_AGE,
            )
        )

        def _closest_pending_push(media_id: int, watched_at: datetime) -> tuple[int, datetime] | None:
            candidates = pending_push_by_media.get(media_id) or []
            in_range = [
                c for c in candidates
                if abs((watched_at - c[1]).total_seconds()) <= PLEX_CONFIRMED_RECONCILE_WINDOW.total_seconds()
            ]
            if not in_range:
                return None
            return min(in_range, key=lambda c: abs((watched_at - c[1]).total_seconds()))

        new_events = 0
        reconciled = 0
        unmatched = 0
        for i, entry in enumerate(history):
            media_id = ratingkey_to_media.get(str(entry.get("ratingKey")))
            if media_id is None:
                unmatched += 1
                continue
            viewed_at = entry.get("viewedAt")
            if not viewed_at:
                unmatched += 1
                continue
            watched_at = datetime.fromtimestamp(viewed_at, tz=timezone.utc).replace(tzinfo=None)
            from core.sync_reconciliation import collecting, collect_watch, _source
            collect_watch(media_id, watched_at)

            if watched_at in confirmed_watched_by_media.get(media_id, ()):
                pass  # already recorded by a previous run of this same backfill
            elif (match := _closest_provisional(media_id, watched_at)) is not None:
                # Confirm the webhook's estimate with Plex's authoritative time,
                # rather than inserting a second row for the same play.
                match_id, match_watched_at = match
                state = collecting(user_id)
                if state:
                    state.watch_confirmations.append((_source.get(), media_id, match_id, match_watched_at, watched_at))
                else:
                    await db.execute(
                        update(WatchEvent).where(WatchEvent.id == match_id).values(watched_at=watched_at, provisional=False)
                    )
                provisional_by_media[media_id].remove(match)
                confirmed_watched_by_media[media_id].add(watched_at)
                reconciled += 1
            elif _has_nearby_confirmed(media_id, watched_at):
                # Echo of Scrob's own synchronous push (#320) - the existing
                # confirmed event's own watched_at is left as-is (it's the
                # user's own action time, more meaningful than Plex's
                # push-receipt time), just don't insert a second row for it.
                reconciled += 1
            elif (pp_match := _closest_pending_push(media_id, watched_at)) is not None:
                # Echo of a push whose original watch was recorded long
                # before it was pushed (#320) - too large a gap from the
                # existing confirmed event's own watched_at for
                # _has_nearby_confirmed above to catch, but close to when
                # this connection actually told Plex to mark it watched.
                # That existing event already covers this play; consume the
                # pending marker instead of inserting a second row.
                pp_id, _ = pp_match
                await db.execute(delete(PlexPendingPush).where(PlexPendingPush.id == pp_id))
                pending_push_by_media[media_id].remove(pp_match)
                reconciled += 1
            else:
                watch_event = WatchEvent(
                    user_id=user_id,
                    media_id=media_id,
                    watched_at=watched_at,
                    completed=True,
                    play_count=1,
                )
                add_watch_event(db, watch_event)
                await db.flush()
                await record_rewatch_progress(db, user_id, media_id, watch_event.id)
                confirmed_watched_by_media[media_id].add(watched_at)
                new_events += 1

            if (i + 1) % _PLEX_HISTORY_CHUNK == 0:
                await db.commit()
                if job_id is not None:
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=i + 1, total_items=len(history)))
                    await db.commit()

        await db.commit()
        return new_events, reconciled, unmatched


def plex_sync_needs_library_scan(conn) -> bool:
    """Whether _run_plex_sync's per-library scan (movies/shows/episodes)
    should run at all. That scan only ever produces collection/watched/
    ratings data, so a connection with all three of those off - e.g. a
    watchlist-only pull - must skip it rather than re-fetching and
    iterating the user's entire Plex library just to throw the results
    away. The watchlist pull itself is a separate step that doesn't depend
    on this scan having run."""
    return bool(getattr(conn, "sync_playback", False) or conn.sync_watched or conn.sync_ratings)


async def run_plex_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_admission.slot(user_id):
        await _run_plex_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_plex_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    print(f"Starting Plex sync for user {user_id}, job {job_id}")
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, current_step="Pulling library",
            ):
                print(f"Plex sync job {job_id} was cancelled before it started - skipping")
                return

            if connection_id is not None:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.id == connection_id,
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "plex",
                    )
                )
            else:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "plex",
                    ).order_by(MediaServerConnection.id.asc()).limit(1)
                )
            conn = conn_result.scalar_one_or_none()

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await settings_store.get_effective_tmdb_key(db, settings)

            if not conn or not conn.url or not conn.token:
                err = "Missing Plex connection (URL or Token)"
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=err))
                await db.commit()
                return

            if not getattr(conn, "libraries_confirmed", True):
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.failed, error_message="Save library selection before syncing this connection"))
                await db.commit()
                return

            p_url = conn.url
            p_token = conn.token

            # Plex's bulk library-listing endpoints (get_movies/get_shows/get_episodes)
            # only ever return viewCount/lastViewedAt/userRating for whichever account
            # the token itself belongs to - there's no per-Home-user view of that data,
            # unlike Jellyfin/Emby's admin-key-plus-user-id model. A connection scoped
            # to a specific Home user via server_username can share the same token as
            # another connection (e.g. the server owner's own), so trusting this bulk
            # watched-status data here would silently attribute the token owner's own
            # plays to whichever Scrob account this connection belongs to.
            # _backfill_plex_watch_history below is the one watched-status path that's
            # actually account-scoped (via Plex's real per-play history + account_id
            # filtering), so it stays the sole source of truth whenever server_username
            # is set - this only affects the redundant bulk pass, not sync_watched
            # itself, which still gates the (correct) backfill call further down.
            plex_watched_state_is_reliable = conn.sync_watched and not conn.server_username

            print("  Fetching Plex libraries...")
            libraries = await plex.get_libraries(p_url, p_token)

            sel_result = await db.execute(
                select(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id)
            )
            selected_keys = {row.library_key for row in sel_result.scalars().all()}
            if selected_keys:
                libraries = [lib for lib in libraries if lib.get("key") in selected_keys]

            did_library_scan = plex_sync_needs_library_scan(conn)
            if not did_library_scan:
                print("  Skipping library scan - collection/watched/ratings sync are all disabled for this connection")
                libraries = []

            print(f"  Found {len(libraries)} libraries to sync")
            stats = {"movies": 0, "episodes": 0, "ratings": 0, "skipped": 0, "errors": 0}
            all_warnings: list[dict] = []
            total_discovered = 0
            _new_watched: set[int] = set()
            _observed_ratings: RatingChanges = {}
            _new_collected: set[int] = set()
            _push_back: dict[int, str] = {}
            _seen_collection_source_ids: set[str] = set()
            # ratingKey -> media_id, accumulated across every movie/show library this
            # run so _backfill_plex_watch_history can resolve play history afterward â€”
            # built here (not via CollectionFile) since it must exist even when
            # sync_collection is off, as watched-history sync doesn't depend on it.
            _plex_ratingkey_to_media: dict[str, int] = {}
            for lib in libraries:
                lib_type = lib.get("type")
                lib_key = lib.get("key")
                lib_title = lib.get("title")
                print(f"  Processing library: {lib_title} ({lib_type})")

                if lib_type == "movie":
                    items = await plex.get_movies(p_url, p_token, lib_key)
                    if movie_limit:
                        items = items[:movie_limit]

                    movies_without_tmdb = [
                        m for m in items
                        if not plex.extract_tmdb_id(m.get("Guid", []))
                        and (plex.extract_imdb_id(m.get("Guid", [])) or m.get("title"))
                    ]
                    if movies_without_tmdb:
                        print(f"    Resolving {len(movies_without_tmdb)} movies via IMDb/title fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_movie_tmdb_id(m: dict) -> None:
                            async with semaphore:
                                guids = m.get("Guid", [])
                                imdb_id = plex.extract_imdb_id(guids)
                                try:
                                    tid = await tmdb.resolve_movie_id(imdb_id, m.get("title"), year=m.get("year"), api_key=tmdb_api_key)
                                    if tid is not None:
                                        m.setdefault("Guid", []).append({"id": f"tmdb://{tid}"})
                                except Exception as e:
                                    print(f"    Could not resolve movie '{m.get('title')}': {e}")

                        await asyncio.gather(*[resolve_movie_tmdb_id(m) for m in movies_without_tmdb])

                    total_discovered += len(items)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling movies"))
                    await db.commit()

                    w = await sync_items(items, MediaType.movie, CollectionSource.plex, db, stats, user_id, job_id, api_key=tmdb_api_key,
                        sync_collection=False, sync_playback=getattr(conn, "sync_playback", False) and not conn.server_username, sync_watched=plex_watched_state_is_reliable, sync_ratings=conn.sync_ratings,
                        new_watched_ids=_new_watched, observed_ratings=_observed_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        ratingkey_to_media_id=_plex_ratingkey_to_media, seen_source_ids=_seen_collection_source_ids)
                    all_warnings.extend(w)

                elif lib_type == "show":
                    shows = await plex.get_shows(p_url, p_token, lib_key)
                    if show_limit:
                        shows = shows[:show_limit]

                    series_tmdb_map = {
                        s.get("ratingKey"): plex.extract_tmdb_id(plex.get_guids(s))
                        for s in shows if plex.extract_tmdb_id(plex.get_guids(s))
                    }

                    shows_without_tmdb = [
                        s for s in shows
                        if s.get("ratingKey") not in series_tmdb_map
                        and (plex.extract_tvdb_id(plex.get_guids(s)) or plex.extract_imdb_id(plex.get_guids(s)))
                    ]

                    if shows_without_tmdb:
                        print(f"    Resolving {len(shows_without_tmdb)} shows via TVDB/IMDb fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_show_tmdb_id(s: dict) -> None:
                            async with semaphore:
                                guids = plex.get_guids(s)
                                tvdb_id = plex.extract_tvdb_id(guids)
                                imdb_id = plex.extract_imdb_id(guids)
                                try:
                                    if tvdb_id:
                                        res = await tmdb.find_by_external_id(tvdb_id, "tvdb_id", api_key=tmdb_api_key)
                                        if res.get("tv_results"):
                                            series_tmdb_map[s["ratingKey"]] = res["tv_results"][0]["id"]
                                            return
                                    if imdb_id:
                                        res = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_api_key)
                                        if res.get("tv_results"):
                                            series_tmdb_map[s["ratingKey"]] = res["tv_results"][0]["id"]
                                            return
                                    title = s.get("title") or s.get("titleSort")
                                    if title:
                                        res = await tmdb.search_shows(title, api_key=tmdb_api_key)
                                        if res.get("results"):
                                            series_tmdb_map[s["ratingKey"]] = res["results"][0]["id"]
                                except Exception as e:
                                    print(f"    Could not resolve show '{s.get('title')}': {e}")

                        await asyncio.gather(*[resolve_show_tmdb_id(s) for s in shows_without_tmdb])

                    total_discovered += len(series_tmdb_map)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling shows"))
                    await db.commit()

                    print(f"    Mapping {len(series_tmdb_map)} shows to TMDB...")
                    show_map, show_id_to_tmdb = await sync_shows_batch(
                        series_tmdb_map, db, api_key=tmdb_api_key
                    )
                    print(f"    Mapped {len(show_map)}/{len(series_tmdb_map)} shows.")

                    if conn.sync_ratings:
                        seasons = await plex.get_seasons(p_url, p_token, lib_key)
                        show_titles = {
                            str(show.get("ratingKey")): str(show.get("title") or "")
                            for show in shows
                        }
                        rated_seasons = [
                            season
                            for season in seasons
                            if season.get("userRating") is not None
                        ]
                        total_discovered += len(rated_seasons)
                        for season in rated_seasons:
                            parent_key = str(season.get("parentRatingKey") or "")
                            show_id = show_map.get(parent_key)
                            show_tmdb_id = show_id_to_tmdb.get(show_id) if show_id else None
                            season_number = season.get("index")
                            if show_tmdb_id is None or season_number is None:
                                stats["skipped"] += 1
                                continue
                            try:
                                async with db.begin_nested():
                                    media = await get_or_create_series_media(
                                        db,
                                        show_tmdb_id,
                                        show_titles.get(parent_key, ""),
                                        tmdb_api_key,
                                    )
                                    key = (media.id, int(season_number))
                                    rating_value = float(season["userRating"])
                                    _observed_ratings[key] = rating_value
                            except Exception as exc:
                                logger.warning(
                                    "Error importing Plex season rating show=%s season=%s: %s",
                                    show_tmdb_id,
                                    season_number,
                                    exc,
                                )
                                stats["errors"] += 1

                        # Whole-show ratings (Plex lets you rate a series itself, not
                        # just its seasons/episodes) - same shape as a season rating
                        # but with season_number=None, matching how the app's own
                        # "rate this show" action on the show's main page stores it.
                        rated_shows = [show for show in shows if show.get("userRating") is not None]
                        total_discovered += len(rated_shows)
                        for show in rated_shows:
                            show_key = str(show.get("ratingKey") or "")
                            show_id = show_map.get(show_key)
                            show_tmdb_id = show_id_to_tmdb.get(show_id) if show_id else None
                            if show_tmdb_id is None:
                                stats["skipped"] += 1
                                continue
                            try:
                                async with db.begin_nested():
                                    media = await get_or_create_series_media(
                                        db,
                                        show_tmdb_id,
                                        show_titles.get(show_key, ""),
                                        tmdb_api_key,
                                    )
                                    key = (media.id, None)
                                    rating_value = float(show["userRating"])
                                    _observed_ratings[key] = rating_value
                            except Exception as exc:
                                logger.warning(
                                    "Error importing Plex show rating show=%s: %s",
                                    show_tmdb_id,
                                    exc,
                                )
                                stats["errors"] += 1

                    unmatched_shows = [s for s in shows if str(s.get("ratingKey")) not in show_map]
                    for s in unmatched_shows:
                        all_warnings.append({
                            "title": s.get("title"),
                            "media_type": "series",
                            "source_id": str(s.get("ratingKey")),
                            "plex_guids": [g.get("id", "") for g in plex.get_guids(s) if isinstance(g, dict)],
                            "reason": "Unmatched on source â€” no TMDB ID available for the series",
                        })

                    print(f"    Fetching episodes for {lib_title}...")
                    items = await plex.get_episodes(p_url, p_token, lib_key)
                    filtered_episodes = [i for i in items if str(i.get("grandparentRatingKey")) in show_map]
                    unmatched_ratingkeys = {str(s.get("ratingKey")) for s in shows if str(s.get("ratingKey")) not in show_map}
                    unmatched_series_episodes = [i for i in items if str(i.get("grandparentRatingKey")) in unmatched_ratingkeys]

                    total_discovered = total_discovered - len(series_tmdb_map) + len(filtered_episodes) + len(unmatched_series_episodes)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling episodes"))
                    await db.commit()

                    w = await sync_items(
                        filtered_episodes, MediaType.episode, CollectionSource.plex,
                        db, stats, user_id, job_id, show_map,
                        api_key=tmdb_api_key, show_id_to_tmdb=show_id_to_tmdb,
                        sync_collection=False, sync_playback=getattr(conn, "sync_playback", False) and not conn.server_username, sync_watched=plex_watched_state_is_reliable, sync_ratings=conn.sync_ratings,
                        new_watched_ids=_new_watched, observed_ratings=_observed_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        ratingkey_to_media_id=_plex_ratingkey_to_media, seen_source_ids=_seen_collection_source_ids,
                    )
                    all_warnings.extend(w)

                    if unmatched_series_episodes:
                        w = await sync_items(
                            unmatched_series_episodes, MediaType.episode, CollectionSource.plex,
                            db, stats, user_id, job_id, {},
                            api_key=tmdb_api_key, show_id_to_tmdb={},
                            sync_collection=False, sync_playback=getattr(conn, "sync_playback", False) and not conn.server_username, sync_watched=plex_watched_state_is_reliable, sync_ratings=conn.sync_ratings,
                            new_watched_ids=_new_watched, observed_ratings=_observed_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                            ratingkey_to_media_id=_plex_ratingkey_to_media, seen_source_ids=_seen_collection_source_ids,
                        )
                        all_warnings.extend(w)

            # â”€â”€ Plex watchlist â†” Scrob list â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            if conn.plex_sync_watchlist:
                await plex_watchlist.reconcile_watchlist(user_id, conn.id, tmdb_api_key)

            backfilled = await _backfill_plex_languages(user_id, conn.id, p_url, p_token, job_id)
            if backfilled:
                print(f"Plex sync job {job_id}: backfilled language data for {backfilled} file(s).")

            if conn.sync_watched:
                new_events, reconciled, unmatched = await _backfill_plex_watch_history(
                    user_id, conn.id, p_url, p_token, conn.server_username, _plex_ratingkey_to_media, job_id,
                    window_minutes=(settings.duplicate_watch_window_minutes or 0) if settings else 0,
                )
                if new_events or reconciled or unmatched:
                    print(
                        f"Plex sync job {job_id}: backfilled {new_events} historical play(s), "
                        f"reconciled {reconciled} webhook estimate(s) ({unmatched} unmatched)."
                    )

            # After the history backfill above, so it never sees this push's echo
            # in the same run - the pending-push record it leaves handles the next.
            pushed_back = await _push_watched_back_to_source(db, user_id, conn, _push_back) if not movie_limit and not show_limit and not stats["errors"] else 0
            if pushed_back:
                print(f"Plex sync job {job_id}: pushed watched state for {pushed_back} newly collected item(s).")

            print(f"Plex sync job {job_id} completed. Stats: {stats}")
            from core.media_server_reconciliation import reconcile_media_server_pull
            accepted_watched, accepted_ratings = await reconcile_media_server_pull(
                db, conn, stats, _new_watched, _observed_ratings,
                complete=not movie_limit and not show_limit and not stats["errors"],
            )
            # The watchlist reconcile above is the one exception: it honors this
            # connection's own plex_push_watchlist flag in both jobs, so pull/push
            # scheduling order can't resurrect items removed on the other side.
            all_warnings = await _stamp_matched_show_warnings(db, user_id, all_warnings)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats=stats, warnings=all_warnings or None, updated_at=func.now()))
            await db.commit()
            from core.pull_propagation import propagate_media_server_pull
            await propagate_media_server_pull(
                db, conn=conn, watched_ids=accepted_watched, ratings=accepted_ratings,
            )
            asyncio.create_task(pre_cache_all_collected_bg())
        except SyncCancelled:
            print(f"Plex sync job {job_id} cancelled")
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now()))
            await db.commit()
        except Exception as e:
            print(f"Plex sync job {job_id} failed: {e}")
            import traceback
            traceback.print_exc()
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()
