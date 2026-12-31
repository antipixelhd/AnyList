# ruff: noqa: F401,F821
"""Synchronization orchestration and repair jobs.

This module is an implementation home. Public imports remain available from the
legacy facade for compatibility with routers, jobs, and test patch targets.
"""


from . import _shared

# Make the shared dependency namespace available while definitions load.
globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

def watched_lookup_failed_warning(media_id: int, media: Media | None, series_name: str | None = None) -> dict:
    """Warning dict for a watch the full-push slow path could not resolve.

    series_name (episodes only) lets Connections group these the same way it
    already groups pull-side unmatched warnings - a large legacy watch
    history against a partial library can produce thousands of these for a
    handful of shows, and one row per episode makes the panel unusable (#400).
    """
    is_episode = bool(media and media.media_type == MediaType.episode)
    return {
        "type": "watched_lookup_failed",
        "media_id": media_id,
        "title": media.title if media else None,
        "media_type": media.media_type.value if media and media.media_type else None,
        "series_name": series_name if is_episode else None,
        "reason": WATCHED_LOOKUP_FAILED_REASON,
    }


async def _run_full_push(user_id: int, connection_id: int, job_id: int) -> None:
    import httpx as _httpx

    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        if not await mark_job_running_unless_cancelled(db, job_id):
            print(f"Full push job {job_id} was cancelled before it started - skipping")
            return

        try:
            conn_result = await db.execute(
                select(MediaServerConnection).where(
                    MediaServerConnection.id == connection_id,
                    MediaServerConnection.user_id == user_id,
                )
            )
            conn = conn_result.scalar_one_or_none()
            if not conn:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message="Connection not found"))
                await db.commit()
                return

            from core.tracking_snapshot import require_stream_reconciliation
            await require_stream_reconciliation(db, conn, full_playback_push=conn.type == 'nuvio' and conn.push_playback)

            if getattr(conn, "push_favorites", False):
                from core.favorite_sync import seed
                await seed(db, user_id, f"connection:{conn.id}")
            if conn.type == "jellyfin" and conn.push_collection:
                from core.streaming_library import retry_pending_library_deliveries
                await retry_pending_library_deliveries(db, user_id, conn.id)
            if conn.type == "stremio":
                settings_result = await db.execute(
                    select(UserSettings).where(UserSettings.user_id == user_id)
                )
                user_settings = settings_result.scalar_one_or_none()
                api_key = await settings_store.get_effective_tmdb_key(db, user_settings)
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(current_step="Pushing to Stremio"))
                await db.commit()
                changed = await stremio_delivery.push_connection(
                    db,
                    conn,
                    user_id,
                    api_key=api_key,
                )
                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(
                        status=SyncStatus.completed,
                        total_items=changed,
                        processed_items=changed,
                        stats={"succeeded": changed, "failed": 0},
                    )
                )
                await db.commit()
                logger.info(
                    "Full Stremio push for connection %s: %s changed items",
                    connection_id,
                    changed,
                )
                return

            if conn.type == "nuvio":
                from models.tracking import StreamBaseline
                baseline = await db.get(StreamBaseline, conn.id)
                if not isinstance(getattr(baseline, "snapshot", None), dict):
                    baseline = None
                settings_result = await db.execute(
                    select(UserSettings).where(UserSettings.user_id == user_id)
                )
                user_settings = settings_result.scalar_one_or_none()
                api_key = await settings_store.get_effective_tmdb_key(db, user_settings)
                library_items = (
                    await nuvio_projection.build_library_items(db, user_id, api_key=api_key, baseline=baseline)
                    if conn.push_collection
                    else []
                )
                current_library_ids = {
                    str(item["content_id"])
                    for item in library_items
                }
                previously_managed_library_ids = set(
                    conn.stremio_pushed_library_ids or []
                )
                removed_library_ids = (
                    previously_managed_library_ids - current_library_ids
                    if conn.push_collection
                    and conn.stremio_pushed_library_ids is not None
                    else set()
                )
                watched_items = (
                    await nuvio_projection.build_watched_items(db, user_id, api_key=api_key,
                        baseline=baseline, tracked_only=True)
                    if conn.push_watched
                    else []
                )
                progress_items = (
                    await nuvio_projection.build_progress_items(db, user_id, api_key=api_key,
                        baseline=baseline, next_up_for_watched_series=True)
                    if conn.push_playback
                    else []
                )
                total = len(library_items) + len(watched_items) + len(progress_items)
                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(total_items=total, processed_items=0, current_step="Pushing to Nuvio")
                )
                await db.commit()

                async def _persist_refresh(session: nuvio.NuvioSession) -> None:
                    conn.token = session.refresh_token
                    await db.commit()

                watched_to_push: list[dict] = []
                async with nuvio.connection_lock(conn.id):
                    # See core/nuvio.py's connection_lock docstring - conn may
                    # have been loaded before another request already rotated
                    # this single-use refresh token while this one waited.
                    await refresh_stream_connection(db, conn)
                    if conn.push_collection:
                        # Remove only IDs a previous successful AnyList push
                        # managed. Remote-only rows remain untouched, while a failed
                        # real-time delta remains retryable on this scheduled push.
                        await nuvio.merge_library(
                            conn.url,
                            conn.token,
                            nuvio_payloads.profile_id(conn),
                            additions=library_items,
                            removed_content_ids=removed_library_ids,
                            on_refresh=_persist_refresh,
                        )
                        conn.stremio_pushed_library_ids = sorted(current_library_ids)
                    if conn.push_watched or conn.push_playback:
                        async with nuvio.httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                            session = await nuvio.refresh_session(conn.url, conn.token, client=client)
                            await _persist_refresh(session)
                            profile = nuvio_payloads.profile_id(conn)
                            def watch_identity(row: dict) -> tuple[str, str, int | None, int | None]:
                                return (str(row.get("content_id") or ""),
                                    str(row.get("content_type") or ""),
                                    row.get("season"), row.get("episode"))
                            remote_watches = (
                                await nuvio._pull_watched_items(client, conn.url, session.access_token, profile)
                                if conn.push_watched or conn.push_playback else []
                            )
                            if conn.push_watched or conn.push_playback:
                                from core.nuvio_visibility import next_up_visibility
                                hidden, visible, seeds = await next_up_visibility(db, user_id, conn.id,
                                    [*remote_watches, *watched_items, *progress_items])
                                await nuvio.update_next_up_dismissals(client, conn.url,
                                    session.access_token, profile, hide=hidden, show=visible, seeds=seeds,
                                    on_written=lambda written: _record_full_push_visibility_echo(
                                        db, conn, written))
                            remote_watch_by_key = {watch_identity(row): row for row in remote_watches}
                            watched_to_push = [item for item in watched_items
                                if watch_identity(item) not in remote_watch_by_key]
                            if any(not isinstance(item.get("watched_at"), int) for item in watched_to_push):
                                raise nuvio.NuvioAPIError("Cannot push a watched item without a numeric watch date")
                            remote_progress = (
                                await nuvio._pull_watch_progress(client, conn.url, session.access_token, profile)
                                if conn.push_playback else []
                            )
                            clear_keys = (
                                await nuvio_projection.progress_keys_to_clear(db, user_id, conn.id, remote_progress)
                                if conn.push_playback else []
                            )
                            if conn.push_playback and progress_items:
                                from core.stream_actions import obsolete_series_marker
                                verified_resumes = (baseline.snapshot or {}).get('verified_nuvio_resumes', {}) if baseline else {}
                                clear_keys = list(dict.fromkeys([
                                    *clear_keys,
                                    *nuvio_payloads.obsolete_progress_keys(remote_progress, progress_items),
                                    *(key for item in progress_items if (key := obsolete_series_marker(
                                        remote_progress, item, verified_resumes.get(str(item['content_id']))))),
                                ]))
                            if clear_keys:
                                await nuvio._rpc(client, conn.url, session.access_token,
                                    "sync_delete_watch_progress", {"p_profile_id": profile, "p_keys": clear_keys})
                            for offset in range(0, len(watched_to_push), nuvio._PAGE_SIZE):
                                await nuvio._rpc(client, conn.url, session.access_token,
                                    "sync_push_watched_items", {"p_profile_id": profile,
                                        "p_items": watched_to_push[offset:offset + nuvio._PAGE_SIZE]})
                            if watched_to_push:
                                confirmed_watches = await nuvio._pull_watched_items(
                                    client, conn.url, session.access_token, profile,
                                )
                                desired_watch_keys = {watch_identity(item) for item in watched_to_push}
                                confirmed_keys = {watch_identity(row) for row in confirmed_watches}
                                if not desired_watch_keys.issubset(confirmed_keys):
                                    raise nuvio.NuvioAPIError(
                                        "Nuvio did not confirm the pushed watched episodes"
                                    )
                                if any(not isinstance(row.get("watched_at"), int)
                                       for row in confirmed_watches
                                       if watch_identity(row) in desired_watch_keys):
                                    raise nuvio.NuvioAPIError(
                                        "Nuvio returned watched items without usable watch dates"
                                    )
                            pushed_progress = []
                            synthetic_progress_keys: set[str] = set()
                            series_activity_keys: set[str] = set()
                            for item in progress_items:
                                payload = dict(item)
                                payload.setdefault("progress_key", f"{payload['content_id']}_s{payload['season']}e{payload['episode']}"
                                    if payload.get("season") is not None else payload["content_id"])
                                if payload.pop("synthetic_resume", False):
                                    synthetic_progress_keys.add(str(payload["progress_key"]))
                                if payload.pop('series_activity', False):
                                    series_activity_keys.add(str(payload['progress_key']))
                                pushed_progress.append(payload)
                            for offset in range(0, len(pushed_progress), nuvio._PAGE_SIZE):
                                await nuvio._rpc(client, conn.url, session.access_token,
                                    "sync_push_watch_progress", {"p_profile_id": profile,
                                        "p_entries": pushed_progress[offset:offset + nuvio._PAGE_SIZE]})
                            if clear_keys or pushed_progress:
                                confirmed_rows = await nuvio._pull_watch_progress(
                                    client, conn.url, session.access_token, profile,
                                )
                                confirmed_by_key: dict[str, list[dict]] = {}
                                for row in confirmed_rows:
                                    if row.get("progress_key"):
                                        confirmed_by_key.setdefault(str(row["progress_key"]), []).append(row)
                                if any(key in confirmed_by_key for key in clear_keys):
                                    raise nuvio.NuvioAPIError("Nuvio did not confirm removal of stale progress")
                                for payload in pushed_progress:
                                    matches = confirmed_by_key.get(str(payload["progress_key"]), [])
                                    if len(matches) != 1 or not nuvio_payloads.progress_matches(matches[0], payload):
                                        raise nuvio.NuvioAPIError("Nuvio did not confirm the pushed progress")
                                from models.tracking import StreamBaseline
                                managed_mappings = await nuvio_projection.progress_mappings_for_items(
                                    db, user_id, pushed_progress,
                                ) if pushed_progress else {}
                                baseline = await db.get(StreamBaseline, conn.id)
                                if baseline is not None:
                                    snapshot = dict(baseline.snapshot or {})
                                    mappings = dict(snapshot.get("mappings", {}))
                                    mappings.update(managed_mappings)
                                    outbound = dict(snapshot.get("outbound", {}))
                                    verified = dict(snapshot.get('verified_nuvio_resumes', {}))
                                    clear_content_ids = {
                                        str(row.get("content_id")) for row in remote_progress
                                        if str(row.get("progress_key") or "") in set(clear_keys)
                                    }
                                    for content_id in clear_content_ids:
                                        outbound.pop(content_id, None)
                                        verified.pop(content_id, None)
                                    from core.stream_actions import nuvio_resume_signature
                                    for payload in pushed_progress:
                                        content_id = str(payload['content_id'])
                                        remote = nuvio_resume_signature(confirmed_by_key[str(payload['progress_key'])][0])
                                        expected = nuvio_resume_signature(payload)
                                        if remote['last_watched'] == expected['last_watched']:
                                            verified[content_id] = {'observed_at': expected['last_watched'], 'remote': remote}
                                            if str(payload['progress_key']) in series_activity_keys & synthetic_progress_keys:
                                                verified[content_id]['series_marker'] = True
                                        outbound[str(payload["content_id"])] = {
                                            field: payload.get(field)
                                            for field in ("position", "duration", "season", "episode", "observed_at")
                                        }
                                        outbound[str(payload["content_id"])]["progress_key"] = payload["progress_key"]
                                        outbound[str(payload["content_id"])]["action"] = "upsert"
                                        outbound[str(payload["content_id"])]["synthetic_resume"] = (
                                            str(payload["progress_key"]) in synthetic_progress_keys
                                        )
                                        if str(payload['progress_key']) in series_activity_keys:
                                            outbound[content_id]['series_activity'] = True
                                        if payload.get("last_watched") is not None:
                                            outbound[str(payload["content_id"])]["last_watched"] = payload["last_watched"]
                                    snapshot["mappings"] = mappings
                                    snapshot["outbound"] = outbound
                                    snapshot['verified_nuvio_resumes'] = verified
                                    baseline.snapshot = snapshot

                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(
                        status=SyncStatus.completed,
                        processed_items=total,
                        stats={
                            "succeeded": len(library_items) + len(watched_to_push) + len(progress_items),
                            "failed": 0,
                            "collection": len(library_items),
                            "watched": len(watched_to_push),
                            "progress": len(progress_items),
                            "already_watched": len(watched_items) - len(watched_to_push),
                        },
                    )
                )
                await db.commit()
                logger.info(
                    "Full Nuvio push for connection %s: %s collection, %s watched, "
                    "and %s progress items",
                    connection_id,
                    len(library_items),
                    len(watched_to_push),
                    len(progress_items),
                )
                return

            conn_source = CollectionSource(conn.type)

            if conn.type == "plex" and conn.plex_push_watchlist:
                # The reconcile can import remote-only items when the pull
                # direction is also enabled, so it needs a TMDB key here too.
                wl_settings_result = await db.execute(
                    select(UserSettings).where(UserSettings.user_id == user_id)
                )
                wl_tmdb_key = await settings_store.get_effective_tmdb_key(db, wl_settings_result.scalar_one_or_none())
                await plex_watchlist.reconcile_watchlist(user_id, conn.id, wl_tmdb_key)

            watched_ids: set[int] = set()
            ratings_map: RatingChanges = {}

            if conn.push_watched:
                # completed only - a WatchEvent can also be a started-but-
                # unfinished play (#253) or a manually logged partial watch,
                # and pushing one of those marks the item fully watched.
                watched_result = await db.execute(
                    select(WatchEvent.media_id).where(
                        WatchEvent.user_id == user_id,
                        WatchEvent.completed == True,  # noqa: E712
                    ).distinct()
                )
                watched_ids = {row[0] for row in watched_result.all()}

                # A show mid-rewatch has deliberately unwatched episodes on
                # the server again (seasons not yet reached this cycle) -
                # pushing full history would re-mark all of them watched and
                # destroy the server's own Next Up/Continue Watching position
                # for that show (#306). Scope those shows' pushed set to what
                # has actually been (re)watched this cycle instead; shows
                # with no active rewatch (or a completed one) keep today's
                # full-history behaviour. The excluded episodes are simply
                # omitted from this push, not actively unmarked, so anyone
                # whose server legitimately has them watched from before the
                # rewatch keeps that - same "don't push_watched=False"
                # asymmetry _handle_unwatch_toggle already relies on.
                show_id_by_media: dict[int, int] = {}
                watched_list = list(watched_ids)
                for i in range(0, len(watched_list), _MAX_IN_PARAMS):
                    chunk = watched_list[i : i + _MAX_IN_PARAMS]
                    rows = await db.execute(
                        select(Media.id, Media.show_id).where(Media.id.in_(chunk), Media.show_id.isnot(None))
                    )
                    show_id_by_media.update(dict(rows.all()))

                show_ids = list(set(show_id_by_media.values()))
                active_rewatches_by_show_id = await get_active_rewatches_for_shows(db, user_id, show_ids) if show_ids else {}
                if active_rewatches_by_show_id:
                    progress_q = await db.execute(
                        select(RewatchProgress.media_id).where(
                            RewatchProgress.rewatch_id.in_([r.id for r in active_rewatches_by_show_id.values()])
                        )
                    )
                    rewatch_progressed_media_ids = {row[0] for row in progress_q.all()}
                    watched_ids = {
                        mid for mid in watched_ids
                        if show_id_by_media.get(mid) not in active_rewatches_by_show_id
                        or mid in rewatch_progressed_media_ids
                    }

            if conn.push_ratings:
                ratings_result = await db.execute(
                    select(Rating.media_id, Rating.season_number, Rating.rating).where(
                        Rating.user_id == user_id,
                        Rating.rating.isnot(None),
                        Rating.episode_order.is_(None),
                    )
                )
                ratings_map = {
                    (media_id, season_number): float(rating)
                    for media_id, season_number, rating in ratings_result.all()
                }

            watched_at_by_media = (
                await db_queries.latest_watched_at(db, user_id, list(watched_ids))
                if watched_ids and conn.type in ("jellyfin", "emby") else {}
            )
            all_media_ids = watched_ids | {media_id for media_id, _ in ratings_map}
            if not all_media_ids:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, total_items=0, processed_items=0))
                await db.commit()
                print(f"Full push for connection {connection_id}: nothing to push")
                return

            # Fast path: items we've already synced from this server have a known source_id
            source_ids_map: dict[int, list[str]] = {}
            all_media_list = list(all_media_ids)
            for i in range(0, len(all_media_list), _MAX_IN_PARAMS):
                chunk = all_media_list[i : i + _MAX_IN_PARAMS]
                files_chunk = await db.execute(
                    select(CollectionFile.source_id, Collection.media_id)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(
                        Collection.user_id == user_id,
                        Collection.media_id.in_(chunk),
                        CollectionFile.source == conn_source,
                        # Not just the source type - a ratingKey/item ID from a
                        # different connection of the same type (e.g. another
                        # Plex server) is meaningless here and would push to
                        # the wrong server. Items missing a connection_id
                        # (pre-migration data) fall through to the slow path.
                        CollectionFile.connection_id == conn.id,
                        CollectionFile.source_id.isnot(None),
                    )
                )
                for source_id, media_id in files_chunk.all():
                    source_ids_map.setdefault(media_id, []).append(source_id)

            # Slow path: unknown items and Plex season ratings need media metadata.
            missing_ids = all_media_ids - set(source_ids_map)
            season_rating_ids = {
                media_id
                for media_id, season_number in ratings_map
                if season_number is not None
            }
            lookup_media_ids = missing_ids | season_rating_ids
            media_info: dict[int, Media] = {}
            show_tmdb_map: dict[int, int] = {}  # show.id â†’ show.tmdb_id
            show_tvdb_map: dict[int, int] = {}  # show.id â†’ show.tvdb_id, fallback for TVDB-only shows (#436)
            show_title_map: dict[int, str] = {}  # show.id â†’ show.title, for grouping lookup-failed warnings (#400)

            if lookup_media_ids:
                media_rows_list = await _select_in_chunks(
                    db,
                    lambda chunk: select(Media).where(Media.id.in_(chunk)),
                    list(lookup_media_ids),
                )
                for media in media_rows_list:
                    media_info[media.id] = media

                show_ids_needed = {m.show_id for m in media_info.values() if m.show_id is not None}
                if show_ids_needed:
                    show_ids_list = list(show_ids_needed)
                    for i in range(0, len(show_ids_list), _MAX_IN_PARAMS):
                        chunk = show_ids_list[i : i + _MAX_IN_PARAMS]
                        show_rows = await db.execute(select(Show.id, Show.tmdb_id, Show.tvdb_id, Show.title).where(Show.id.in_(chunk)))
                        for row in show_rows.all():
                            show_tmdb_map[row[0]] = row[1]
                            if row[2] is not None:
                                show_tvdb_map[row[0]] = row[2]
                            show_title_map[row[0]] = row[3]

            # For Jellyfin/Emby, AnyProviderIdEquals can't be trusted to
            # narrow results on every server version - a per-item lookup can
            # silently degrade into a full library scan (#300). When this job
            # actually needs live lookups against one of those connections,
            # build a movie/series tmdb_id -> item_id index once up front
            # instead, so every per-item lookup below is a dict lookup (or,
            # for episodes, one cheap SeriesId-scoped request) rather than a
            # request against the unreliable filter.
            jellyfin_movie_index: dict[int, str] = {}
            jellyfin_series_index: dict[int, str] = {}
            jellyfin_series_tvdb_index: dict[int, str] = {}
            if conn.type in ("jellyfin", "emby") and media_info:
                client_mod = jellyfin if conn.type == "jellyfin" else emby
                if any(m.media_type == MediaType.movie for m in media_info.values()):
                    jellyfin_movie_index = await client_mod.build_tmdb_index(conn.url, conn.token, "Movie")
                if any(m.media_type == MediaType.episode for m in media_info.values()):
                    jellyfin_series_index = await client_mod.build_tmdb_index(conn.url, conn.token, "Series")
                    # Shows Scrob only ever matched via TVDB (e.g. a legacy-agent
                    # Plex library) have no Show.tmdb_id at all, so the index
                    # above can never resolve them - only build this second,
                    # TVDB-keyed index when at least one such show is actually
                    # in play (#436).
                    if any(
                        m.media_type == MediaType.episode and m.show_id and not show_tmdb_map.get(m.show_id) and show_tvdb_map.get(m.show_id)
                        for m in media_info.values()
                    ):
                        jellyfin_series_tvdb_index = await client_mod.build_tvdb_index(conn.url, conn.token, "Series")

            # Build push list: (action, source_id, [rating])
            push_items: list[tuple] = []

            # Jellyfin/Emby's UserDataSaved webhook can echo a mark-watched push
            # straight back and, without this, land as a brand new WatchEvent
            # stamped at push time (see #247/#251). Its echo-suppression token
            # is armed in _push_watched_group below, right before the actual
            # mark_watched call - not here, up front: a full push of a large
            # library runs well past the token's 10-minute TTL, so anything
            # armed at the start of the job would have expired before its own
            # echo came back (#372).
            echoes_watched = conn.type in ("jellyfin", "emby")

            # A combined multi-episode file (Jellyfin/Emby's IndexNumber..
            # IndexNumberEnd) is ONE server item shared by N local media rows.
            # Pushing watched N times - once per row, as the code used to -
            # makes the server echo N times, and each echo (correctly) expands
            # over all N rows, since the payload can't say which sub-episode
            # triggered it. N echoes x N rows raced the 5-minute duplicate
            # guard below into writing spurious WatchEvent rows even though N
            # tokens were armed for exactly N echoes (#298). Grouping every
            # media row by its resolved server item id and sending exactly one
            # mark_watched per group - after arming a token for every row in
            # it - balances the books: one echo, expanded over exactly the
            # rows whose tokens were armed for it.
            watched_sid_to_mids: dict[str, set[int]] = {}
            # Jellyfin/Emby's own watched state for every sid in
            # watched_sid_to_mids, batch-fetched right before the push loop
            # below runs (see #362) - _already_watched_on_server then reads
            # this instead of making its own request per item.
            jellyfin_watched_state: dict[str, bool] = {}

            if conn.push_watched:
                for mid in watched_ids:
                    for sid in source_ids_map.get(mid, []):
                        if echoes_watched:
                            watched_sid_to_mids.setdefault(sid, set()).add(mid)
                        else:
                            push_items.append(("watched", sid, mid))

            if conn.push_ratings:
                for (mid, season_number), rating in ratings_map.items():
                    if season_number is not None:
                        continue
                    for sid in source_ids_map.get(mid, []):
                        push_items.append(("rating", sid, rating))

            # Items that need live lookup: defer as coroutines resolved during push.
            lookup_items: list[tuple] = []
            # Watched items still needing a live server-item lookup (Jellyfin/
            # Emby only) - resolved up front, below, so a combined file with
            # some rows already known and some still missing still lands in
            # one shared group instead of being pushed twice.
            watched_lookup_mids: list[int] = []

            if missing_ids:
                if conn.push_watched:
                    for mid in watched_ids & missing_ids:
                        if mid in media_info:
                            if echoes_watched:
                                watched_lookup_mids.append(mid)
                            else:
                                lookup_items.append(("watched", mid))
                if conn.push_ratings:
                    for key, rating in ratings_map.items():
                        mid, season_number = key
                        if season_number is None and mid in missing_ids and mid in media_info:
                            lookup_items.append(("rating", mid, rating))
            if conn.type == "plex" and conn.push_ratings:
                for (mid, season_number), rating in ratings_map.items():
                    if season_number is not None and mid in media_info:
                        lookup_items.append(("season_rating", mid, season_number, rating))

            watched_group_row_count = sum(len(mids) for mids in watched_sid_to_mids.values())
            total = len(push_items) + len(lookup_items) + watched_group_row_count + len(watched_lookup_mids)
            if total == 0:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, total_items=0, processed_items=0))
                await db.commit()
                print(f"Full push for connection {connection_id}: no items found for this server")
                return

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total, processed_items=0, current_step="Pushing watched status & ratings"))
            await db.commit()
            print(f"Full push for connection {connection_id}: pushing {total} items ({len(push_items)} known, {len(lookup_items)} via live lookup, {watched_group_row_count} watched rows in {len(watched_sid_to_mids)} groups, {len(watched_lookup_mids)} watched rows pending lookup)...")

            sem = asyncio.Semaphore(10)
            # Separate, higher limit for _resolve_watched_lookup only - a
            # read-only "does this exist" check, unlike everything else
            # sharing `sem` (which also issues mutating mark_watched/
            # set_rating calls and is kept conservative on purpose). A large
            # legacy watch history against a partial library can mean
            # thousands of these, almost all misses, and gating them behind
            # the same limit as writes made a full push take minutes longer
            # than it needed to (#400).
            lookup_sem = asyncio.Semaphore(25)
            _PROGRESS_INTERVAL = 20

            def _extract_source_id(item_dict: dict | None) -> str | None:
                if not item_dict:
                    return None
                if conn.type == "plex":
                    rk = item_dict.get("ratingKey")
                    return str(rk) if rk else None
                return item_dict.get("Id")

            async def _find_source_id(mid: int) -> str | None:
                m = media_info.get(mid)
                if not m:
                    return None
                if m.media_type == MediaType.movie:
                    if not m.tmdb_id:
                        return None
                    if conn.type == "plex":
                        found = await plex.find_movie_by_tmdb_id(conn.url, conn.token, m.tmdb_id)
                    else:
                        # Resolved from the job's pre-built index (#300) -
                        # already the item id itself, no request needed.
                        return jellyfin_movie_index.get(m.tmdb_id)
                elif m.media_type == MediaType.episode:
                    show_tmdb = show_tmdb_map.get(m.show_id) if m.show_id else None
                    show_tvdb = show_tvdb_map.get(m.show_id) if m.show_id else None
                    if (not show_tmdb and not show_tvdb) or m.season_number is None or m.episode_number is None:
                        return None
                    if conn.type == "plex":
                        if not show_tmdb:
                            return None
                        found = await plex.find_episode_by_ids(conn.url, conn.token, show_tmdb, m.season_number, m.episode_number)
                    else:
                        series_id = jellyfin_series_index.get(show_tmdb) if show_tmdb else None
                        if not series_id and show_tvdb:
                            series_id = jellyfin_series_tvdb_index.get(show_tvdb)
                        if not series_id:
                            return None
                        client_mod = jellyfin if conn.type == "jellyfin" else emby
                        found = await client_mod.find_episode_in_series(
                            conn.url, conn.token, series_id, m.season_number, m.episode_number, user_id=conn.server_user_id
                        )
                else:
                    return None
                return _extract_source_id(found)

            async def _already_watched_on_server(sid: str) -> bool | None:
                """Plex's /:/scrobble (and Jellyfin/Emby's mark-watched call)
                are not idempotent - calling them on an item the server
                already shows as watched still bumps its last-viewed
                timestamp and mints a fresh watch-history/activity entry
                dated today, with no way to backdate it. Unconditionally
                re-pushing a user's entire watched history on every full
                push was silently corrupting the server's own watch
                history/activity feed on every run (#302). Always check the
                server's own current state first and skip the push
                entirely when it already agrees.

                Returns None when the check itself couldn't be completed
                (network error, item not found) - callers must treat that
                the same as "don't push": guessing wrong here risks the
                exact corruption this exists to prevent, whereas skipping a
                genuinely-new watch just means it's retried on the next
                full push instead.
                """
                try:
                    if conn.type == "plex":
                        item = await plex.get_item(conn.url, conn.token, sid)
                        if item is None:
                            return None
                        return int(item.get("viewCount") or 0) > 0
                    else:
                        # Batch-fetched up front into jellyfin_watched_state
                        # (#362) instead of a get_item call per sid here - a
                        # sid missing from it means "not found", the same
                        # signal get_item's None used to carry.
                        return jellyfin_watched_state.get(sid)
                except Exception:
                    return None

            async def _push_known(client: _httpx.AsyncClient, item: tuple) -> bool:
                async with sem:
                    try:
                        if item[0] == "watched":
                            sid = item[1]
                            already = await _already_watched_on_server(sid)
                            if already is None:
                                return False
                            if already:
                                return True
                            if conn.type == "plex":
                                ok = await plex.mark_watched(conn.url, conn.token, sid, client=client)
                                if ok:
                                    await outbound_sync.record_plex_pending_push(user_id, item[2])
                                return ok
                            elif conn.type == "jellyfin":
                                return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(item[2]))
                            else:
                                return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(item[2]))
                        else:
                            sid, rating = item[1], item[2]
                            if conn.type == "plex":
                                return await plex.set_rating(conn.url, conn.token, sid, rating, client=client)
                            elif conn.type == "jellyfin":
                                return await jellyfin.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                            else:
                                return await emby.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                    except Exception:
                        return False

            async def _push_lookup(client: _httpx.AsyncClient, item: tuple) -> bool:
                async with sem:
                    try:
                        mid = item[1]
                        if item[0] == "season_rating":
                            media = media_info.get(mid)
                            if not media or not media.tmdb_id:
                                return False
                            sid = await plex.resolve_season_rating_key(
                                conn.url,
                                conn.token,
                                media.tmdb_id,
                                item[2],
                            )
                            if not sid:
                                return False
                            return await plex.set_rating(
                                conn.url,
                                conn.token,
                                sid,
                                item[3],
                                client=client,
                            )
                        sid = await _find_source_id(mid)
                        if not sid:
                            return False
                        if item[0] == "watched":
                            already = await _already_watched_on_server(sid)
                            if already is None:
                                return False
                            if already:
                                return True
                            if conn.type == "plex":
                                ok = await plex.mark_watched(conn.url, conn.token, sid, client=client)
                                if ok:
                                    await outbound_sync.record_plex_pending_push(user_id, mid)
                                return ok
                            elif conn.type == "jellyfin":
                                watch_echo.mark_pushed_watched(user_id, mid)
                                return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(mid))
                            else:
                                watch_echo.mark_pushed_watched(user_id, mid)
                                return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(mid))
                        else:
                            rating = item[2]
                            if conn.type == "plex":
                                return await plex.set_rating(conn.url, conn.token, sid, rating, client=client)
                            elif conn.type == "jellyfin":
                                return await jellyfin.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                            else:
                                return await emby.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                    except Exception:
                        return False

            async def _resolve_watched_lookup(mid: int) -> tuple[int, str | None]:
                async with lookup_sem:
                    return mid, await _find_source_id(mid)

            async def _push_watched_group(client: _httpx.AsyncClient, sid: str, mids: set[int]) -> bool:
                # One deduped mark_watched per server item, expanded over the N
                # local rows that share it (#298). The echo-suppression token
                # for every one of those rows is armed here, immediately before
                # the call - not when this group was queued: on a long push
                # that was minutes ago, past the token's 10-minute TTL (#372).
                # Arming only once the already-watched checks have passed also
                # means a skipped push leaves no stray token behind.
                async with sem:
                    try:
                        already = await _already_watched_on_server(sid)
                        if already is None:
                            return False
                        if already:
                            return True
                        for mid in mids:
                            watch_echo.mark_pushed_watched(user_id, mid)
                        group_played_at = max(
                            (watched_at_by_media[mid] for mid in mids if watched_at_by_media.get(mid) is not None),
                            default=None,
                        )
                        if conn.type == "jellyfin":
                            return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=group_played_at)
                        else:
                            return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=group_played_at)
                    except Exception:
                        return False

            done = 0
            succeeded = 0
            failed_count = 0
            # Items where the server-side item couldn't be resolved at all
            # (as opposed to a transient push/network failure) - the "silent
            # drop" the job's own stats.failed count doesn't call out on its
            # own (#300).
            lookup_warnings: list[dict] = []

            async with _httpx.AsyncClient(timeout=_httpx.Timeout(15.0), follow_redirects=False) as client:
                if watched_lookup_mids:
                    resolved = await asyncio.gather(*[_resolve_watched_lookup(mid) for mid in watched_lookup_mids])
                    newly_failed = 0
                    for mid, sid in resolved:
                        if sid:
                            watched_sid_to_mids.setdefault(sid, set()).add(mid)
                        else:
                            newly_failed += 1
                            m = media_info.get(mid)
                            series_name = show_title_map.get(m.show_id) if m and m.show_id else None
                            lookup_warnings.append(watched_lookup_failed_warning(mid, m, series_name=series_name))
                    if newly_failed:
                        done += newly_failed
                        failed_count += newly_failed
                        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                        await db.commit()
                        await raise_if_cancelled(db, job_id)

                # Every sid that will need an already-watched check below is
                # now known (watched_sid_to_mids is fully populated, including
                # anything just resolved above) - fetch Jellyfin/Emby's own
                # watched state for all of them in one batched pass instead of
                # a get_item call per sid inside _already_watched_on_server
                # (#362). Plex still checks per-item (plex.get_item), which
                # this doesn't touch.
                if conn.type in ("jellyfin", "emby") and watched_sid_to_mids:
                    client_mod = jellyfin if conn.type == "jellyfin" else emby
                    jellyfin_watched_state = await client_mod.get_items_watched_state(
                        conn.url, conn.token, list(watched_sid_to_mids.keys()),
                        user_id=conn.server_user_id, client=client,
                    )

                # (coroutine, weight) pairs - a grouped watched push counts as
                # every media row it covers once it resolves, not as 1, so
                # processed_items still sums to total at completion.
                weighted: list[tuple] = (
                    [(_push_known(client, item), 1) for item in push_items]
                    + [(_push_lookup(client, item), 1) for item in lookup_items]
                    + [(_push_watched_group(client, sid, mids), len(mids)) for sid, mids in watched_sid_to_mids.items()]
                )

                async def _weighted(coro, weight: int) -> tuple[bool, int]:
                    return await coro, weight

                for future in asyncio.as_completed([_weighted(c, w) for c, w in weighted]):
                    result, weight = await future
                    prev_done = done
                    done += weight
                    if result is True:
                        succeeded += weight
                    else:
                        failed_count += weight
                    if done // _PROGRESS_INTERVAL != prev_done // _PROGRESS_INTERVAL:
                        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                        await db.commit()
                        await raise_if_cancelled(db, job_id)

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.completed,
                processed_items=total,
                stats={"succeeded": succeeded, "failed": failed_count},
                warnings=lookup_warnings or None,
            ))
            await db.commit()
            print(f"Full push for connection {connection_id}: {succeeded}/{total} succeeded, {failed_count} failed"
                  f"{f', {len(lookup_warnings)} unresolved lookups' if lookup_warnings else ''}")

        except SyncCancelled:
            print(f"Full push for connection {connection_id} cancelled")
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled))
            await db.commit()

        except Exception as e:
            import traceback
            traceback.print_exc()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()


async def run_heal(user_id: int, api_key: str, job_id: int | None = None):
    from models.show import Show
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        async def _update_job(**kwargs):
            if job_id is None:
                return
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(updated_at=func.now(), **kwargs))
            await db.commit()

        try:
            await _update_job(status=SyncStatus.running)
            await raise_if_cancelled(db, job_id)

            # â”€â”€ Phase 1: Re-enrich items that have show linkage but missing poster â”€â”€
            coll_q = await db.execute(
                select(Media)
                .join(Collection, Collection.media_id == Media.id)
                .where(
                    Collection.user_id == user_id,
                    Media.poster_path.is_(None),
                )
            )
            items = coll_q.scalars().all()

            movies = [m for m in items if m.media_type == MediaType.movie and m.tmdb_id]
            # Episodes enriched from TVDB (see #101) have no real TMDB
            # counterpart to re-fetch â€” retrying would just 404 every time.
            episodes = [
                m for m in items
                if m.media_type == MediaType.episode and m.show_id and m.season_number is not None
                and m.episode_number is not None and not is_unmapped_tvdb_episode(m)
            ]

            if movies or episodes:
                print(f"Heal: {len(movies)} movies, {len(episodes)} episodes to re-enrich for user {user_id}")

                show_ids = list({m.show_id for m in episodes})
                show_tmdb_map: dict[int, int] = {}
                if show_ids:
                    shows_q = await db.execute(select(Show).where(Show.id.in_(show_ids)))
                    for s in shows_q.scalars().all():
                        if s.tmdb_id:
                            show_tmdb_map[s.id] = s.tmdb_id

                to_enrich = [(m, None) for m in movies] + [
                    (m, show_tmdb_map[m.show_id]) for m in episodes if m.show_id in show_tmdb_map
                ]
                await _update_job(total_items=len(to_enrich), processed_items=0, current_step="Re-enriching metadata")
                await batch_enrich_items(db, to_enrich, api_key=api_key, user_id=user_id)
                await db.commit()
                await _update_job(processed_items=len(to_enrich))
                print(f"Heal: re-enriched {len(to_enrich)} items for user {user_id}")
            else:
                print(f"Heal: nothing to re-enrich for user {user_id}")
                await _update_job(total_items=0, processed_items=0, current_step="Re-enriching metadata")

            await raise_if_cancelled(db, job_id)

            # â”€â”€ Phase 2: Recover orphaned episodes via Jellyfin/Emby â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            # Webhook-created episodes may have show_id=None if the show wasn't in
            # the DB yet. Look them up by their source ID to re-link and enrich them.
            orphan_q = await db.execute(
                select(Media, CollectionFile, MediaServerConnection)
                .join(Collection, Collection.media_id == Media.id)
                .join(CollectionFile, CollectionFile.collection_id == Collection.id)
                .join(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
                .where(
                    Collection.user_id == user_id,
                    Media.media_type == MediaType.episode,
                    Media.show_id.is_(None),
                    Media.season_number.isnot(None),
                    Media.episode_number.isnot(None),
                    CollectionFile.source.in_([CollectionSource.jellyfin, CollectionSource.emby]),
                    CollectionFile.connection_id.isnot(None),
                )
            )
            orphan_rows = orphan_q.all()

            if orphan_rows:
                await _update_job(current_step="Recovering orphaned episodes")
                recovered = 0
                seen: set[int] = set()
                for orphan_media, coll_file, conn in orphan_rows:
                    if orphan_media.id in seen:
                        continue
                    seen.add(orphan_media.id)
                    try:
                        # user_id is required here - Jellyfin's admin-only Items/{id}
                        # endpoint (no Users/ prefix) throws server-side for a
                        # non-admin token (see #179).
                        item_data = await jellyfin.get_item(conn.url, conn.token, coll_file.source_id, user_id=conn.server_user_id)
                        if not item_data:
                            continue
                        series_id = item_data.get("SeriesId")
                        if not series_id:
                            continue
                        series_data = await jellyfin.get_item(conn.url, conn.token, series_id, user_id=conn.server_user_id)
                        if not series_data:
                            continue
                        series_tmdb_raw = series_data.get("ProviderIds", {}).get("Tmdb")
                        if not series_tmdb_raw:
                            continue
                        series_tmdb_id = int(series_tmdb_raw)
                        show = await show_metadata.find_or_create_show(db, series_tmdb_id, api_key)
                        orphan_media.show_id = show.id
                        orphan_media = await enrich_media_safely(db, orphan_media, api_key=api_key, series_tmdb_id=series_tmdb_id)
                        recovered += 1
                    except Exception as e:
                        print(f"Heal: failed to recover orphan '{orphan_media.title}' (id={orphan_media.id}): {e}")
                if recovered:
                    await db.commit()
                print(f"Heal: recovered {recovered}/{len(seen)} orphaned episode(s) for user {user_id}")

            await _update_job(status=SyncStatus.completed, stats={"healed": True})
            asyncio.create_task(pre_cache_all_collected_bg())

        except SyncCancelled:
            print(f"Heal job {job_id} cancelled for user {user_id}")
            await _update_job(status=SyncStatus.cancelled)

        except Exception as e:
            print(f"Heal failed for user {user_id}: {e}")
            import traceback
            traceback.print_exc()
            await _update_job(status=SyncStatus.failed, error_message=str(e)[:900])


async def _stamp_matched_show_warnings(db: AsyncSession, user_id: int, warnings: list[dict]) -> list[dict]:
    """Auto-stamp warnings for shows that have already been TVDB-matched by this user.

    On every sync, series/episode warnings are regenerated fresh without matched state.
    This helper checks each warning title against already-matched Media rows and stamps
    matched:true + tvdb/show info so the panel renders the correct badge without requiring
    the user to re-run the match action.
    """
    from sqlalchemy import func as sa_func

    titles = set()
    for w in warnings:
        t = w.get("title") or w.get("series_name")
        if t:
            titles.add(t.lower())

    if not titles:
        return warnings

    # Find any episode Media row per matched title (show_id set, show has tvdb_id)
    matched_ep_result = await db.execute(
        select(Media, Show)
        .join(Collection, Collection.media_id == Media.id)
        .join(Show, Show.id == Media.show_id)
        .where(
            Collection.user_id == user_id,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            Show.tvdb_id.isnot(None),
            sa_func.lower(Media.tmdb_data["show_title"].astext).in_(list(titles)),
        )
        .limit(len(titles) * 5)
    )
    title_to_show: dict[str, Show] = {}
    for media, show in matched_ep_result.all():
        key = (media.tmdb_data or {}).get("show_title", "").lower()
        if key and key not in title_to_show:
            title_to_show[key] = show

    if not title_to_show:
        return warnings

    stamped = []
    for w in warnings:
        raw_title = w.get("title") or w.get("series_name") or ""
        show = title_to_show.get(raw_title.lower())
        if show and not w.get("matched"):
            stamped.append({
                **w,
                "matched": True,
                "matched_tvdb_id": show.tvdb_id,
                "matched_show_id": show.tmdb_id,
                "matched_show_title": show.title,
            })
        else:
            stamped.append(w)
    return stamped
