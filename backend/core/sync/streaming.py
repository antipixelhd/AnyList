# ruff: noqa: F401,F821
"""Streaming provider synchronization.

This module is an implementation home. Public imports remain available from the
legacy facade for compatibility with routers, jobs, and test patch targets.
"""


from . import _shared

# Make the shared dependency namespace available while definitions load.
globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

def _parse_nuvio_tmdb_id(content_id: object) -> int | None:
    value = str(content_id or "")
    if not value.startswith("tmdb:"):
        return None
    try:
        return int(value[5:])
    except ValueError:
        return None


async def _resolve_nuvio_tmdb_ids(
    records: list[dict],
    db: AsyncSession,
    user_id: int,
    api_key: str,
    source: CollectionSource = CollectionSource.nuvio,
) -> dict[str, int]:
    content_types: dict[str, str] = {}
    resolved: dict[str, int] = {}
    for record in records:
        content_id = str(record.get("content_id") or "").strip()
        if not content_id:
            continue
        if tmdb_id := _parse_nuvio_tmdb_id(content_id):
            resolved[content_id] = tmdb_id
        elif re.fullmatch(r"tt\d+", content_id, flags=re.IGNORECASE):
            content_types.setdefault(content_id, str(record.get("content_type") or "").lower())

    unresolved = set(content_types) - set(resolved)
    if unresolved:
        existing_result = await db.execute(
            select(CollectionFile.source_id, Media.tmdb_id)
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .join(Media, Media.id == Collection.media_id)
            .where(
                Collection.user_id == user_id,
                CollectionFile.source == source,
                Media.tmdb_id.isnot(None),
            )
        )
        for source_id, tmdb_id in existing_result.all():
            parts = str(source_id).split(":")
            if len(parts) >= 2 and parts[1] in unresolved:
                resolved[parts[1]] = int(tmdb_id)
        unresolved -= set(resolved)

    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

    async def resolve_imdb_id(content_id: str) -> None:
        async with semaphore:
            try:
                result = await tmdb.find_by_external_id(content_id, "imdb_id", api_key=api_key)
                result_key = "movie_results" if content_types[content_id] == "movie" else "tv_results"
                matches = result.get(result_key) or []
                identities = {int(match['id']) for match in matches if match.get('id') is not None}
                if len(identities) == 1:
                    resolved[content_id] = identities.pop()
            except Exception as exc:
                logger.warning(
                    "Failed to resolve Nuvio IMDb ID %s through TMDB: %s",
                    content_id,
                    exc,
                )

    if unresolved:
        await asyncio.gather(*(resolve_imdb_id(content_id) for content_id in sorted(unresolved)))
        logger.info(
            "Resolved %s/%s new Nuvio IMDb IDs through TMDB",
            len(unresolved & set(resolved)),
            len(unresolved),
        )
    return resolved


def _nuvio_datetime(epoch_ms: object) -> datetime | None:
    from core.watch_dates import normalize_watch_datetime
    return normalize_watch_datetime(epoch_ms)


def _normalize_nuvio_item(
    record: dict,
    profile_id: int,
    watched: bool = False,
    tmdb_id: int | None = None,
) -> tuple[MediaType, dict] | None:
    tmdb_id = tmdb_id or _parse_nuvio_tmdb_id(record.get("content_id"))
    if tmdb_id is None:
        return None

    content_type = str(record.get("content_type") or "").lower()
    if content_type == "tv":
        content_type = "series"
    season = record.get("season")
    episode = record.get("episode")
    is_episode = content_type == "series" and season is not None and episode is not None
    if content_type == "movie":
        media_type = MediaType.movie
    elif is_episode:
        media_type = MediaType.episode
    elif content_type == "series":
        media_type = MediaType.series
    else:
        return None

    content_id = str(record["content_id"])
    source_id = f"{profile_id}:{content_id}"
    if is_episode:
        source_id = f"{source_id}:s{season}e{episode}"
    last_played = _nuvio_datetime(record.get("watched_at") or record.get("last_watched"))
    title = record.get("title") or record.get("name") or content_id

    item = {
        "Id": source_id,
        "Name": title,
        "ProviderIds": {} if is_episode else {"Tmdb": str(tmdb_id)},
        "MediaStreams": [],
        "Path": None,
        "SeriesId": content_id if is_episode else None,
        "SeriesName": title if is_episode else None,
        "ParentIndexNumber": int(season) if season is not None else None,
        "IndexNumber": int(episode) if episode is not None else None,
        "UserData": {
            "Played": watched,
            "PlayCount": 1 if watched else 0,
            "LastPlayedDate": last_played.isoformat() if last_played else None,
            "SharedWatchDate": bool(record.get('date_shared')),
        },
    }
    return media_type, item


async def _apply_nuvio_watch_history(
    db: AsyncSession,
    user_id: int,
    rows: list[dict],
    show_map: dict[str, int],
    tmdb_ids: dict[str, int],
    *,
    include_unknown_dates: bool = False,
    dedupe_by_media_id_only: bool = False,
    episode_state_only: bool = False,
    sync_playback: bool = False,
) -> set[int]:
    # Only movies are "standalone" watch targets. A show-level row (no
    # season/episode) is a rollup of its episodes and is skipped below, so it
    # never needs a Media lookup here. See #358.
    standalone_tmdb_ids = {
        tmdb_id
        for row in rows
        if str(row.get("content_type") or "").lower() == "movie"
        if (tmdb_id := tmdb_ids.get(str(row.get("content_id") or ""))) is not None
    }
    standalone_by_key: dict[tuple[MediaType, int], Media] = {}
    if standalone_tmdb_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(
                Media.media_type == MediaType.movie,
                Media.tmdb_id.in_(chunk),
            ),
            list(standalone_tmdb_ids),
        )
        standalone_by_key = {
            (media.media_type, media.tmdb_id): media
            for media in rows_found
            if media.tmdb_id is not None
        }

    show_ids = set(show_map.values())
    episodes_by_key: dict[tuple[int, int, int], Media] = {}
    if show_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(
                Media.media_type == MediaType.episode,
                Media.show_id.in_(chunk),
            ),
            list(show_ids),
        )
        episodes_by_key = {
            (media.show_id, media.season_number, media.episode_number): media
            for media in rows_found
            if media.show_id is not None
            and media.season_number is not None
            and media.episode_number is not None
        }

    candidates: list[tuple[Media, datetime | None, bool]] = []
    for row in rows:
        content_id = str(row.get("content_id") or "")
        tmdb_id = tmdb_ids.get(content_id)
        watched_at = _nuvio_datetime(row.get("watched_at"))
        if tmdb_id is None or (watched_at is None and not include_unknown_dates):
            continue
        content_type = str(row.get("content_type") or "").lower()
        season = row.get("season")
        episode = row.get("episode")
        if content_type == "movie":
            media = standalone_by_key.get((MediaType.movie, tmdb_id))
        elif season is None or episode is None:
            # A show-level "watched" row (no season/episode) is a rollup of its
            # episodes, not a watchable item - recording it would create a
            # bogus series-level watch event alongside the real episode ones.
            # See #358.
            continue
        else:
            show_id = show_map.get(content_id)
            media = (
                episodes_by_key.get((show_id, int(season), int(episode)))
                if show_id is not None
                else None
            )
        if media is not None:
            candidates.append((media, watched_at, bool(row.get('date_shared'))))

    if not candidates:
        return set()
    media_ids = {media.id for media, _, _ in candidates}
    from core.watch_dates import inferred_watch_datetime, reconcile_inferred_watch_date
    existing_by_media: dict[int, list[datetime | None]] = {}
    media_id_list = list(media_ids)
    for i in range(0, len(media_id_list), _MAX_IN_PARAMS):
        existing_result = await db.execute(
            select(WatchEvent.media_id, WatchEvent.watched_at).where(
                WatchEvent.user_id == user_id,
                WatchEvent.media_id.in_(media_id_list[i : i + _MAX_IN_PARAMS]),
                WatchEvent.completed.is_(True),
            )
        )
        for existing_media_id, existing_watched_at in existing_result.all():
            existing_by_media.setdefault(existing_media_id, []).append(existing_watched_at)

    window_minutes = await get_dedup_window_minutes(db, user_id)
    added_media_ids: set[int] = set()
    new_events: list[WatchEvent] = []
    for media, watched_at, shared_date in candidates:
        times = existing_by_media.get(media.id, [])
        if not shared_date and watched_at is not None and await reconcile_inferred_watch_date(
            db, user_id, media.id, watched_at, authoritative=True,
        ):
            existing_by_media.setdefault(media.id, []).append(watched_at)
            continue
        if dedupe_by_media_id_only or (episode_state_only and media.media_type == MediaType.episode):
            if times:
                continue
        elif watched_at is None:
            # An undated watched flag does not prove a new rewatch when any
            # completed play already exists for this title.
            if times:
                continue
        elif is_duplicate_watch_time({media.id: [t for t in times if t is not None]}, media.id, watched_at, window_minutes):
            continue
        event = WatchEvent(
            user_id=user_id,
            media_id=media.id,
            watched_at=watched_at or inferred_watch_datetime(),
            date_inferred=watched_at is None or shared_date,
            date_shared=shared_date,
            completed=True,
            play_count=1,
            progress_percent=1.0,
        )
        add_watch_event(db, event)
        new_events.append(event)
        # Keep in sync - a duplicate row later in the same batch must still be
        # caught, or it'd create a second WatchEvent for it in one sync run.
        existing_by_media.setdefault(media.id, []).append(event.watched_at)
        added_media_ids.add(media.id)
    # A watched-only delta can arrive without a final progress row. Clear
    # only resumes covered by a dated completion, preserving later rewatches.
    if sync_playback and new_events:
        await db.flush()
        ids = list(added_media_ids)
        for offset in range(0, len(ids), _MAX_IN_PARAMS):
            await db.execute(delete(PlaybackProgress).where(
                PlaybackProgress.user_id == user_id,
                PlaybackProgress.media_id.in_(ids[offset:offset + _MAX_IN_PARAMS]),
                select(WatchEvent.id).where(
                    WatchEvent.user_id == user_id, WatchEvent.completed.is_(True),
                    WatchEvent.media_id == PlaybackProgress.media_id,
                    WatchEvent.watched_at >= PlaybackProgress.updated_at,
                    WatchEvent.date_inferred.is_(False),
                ).exists(),
            ).execution_options(synchronize_session=False))
    await db.commit()
    for event in new_events:
        await record_rewatch_progress(db, user_id, event.media_id, event.id)
    if new_events:
        await db.commit()
    return added_media_ids


async def _apply_nuvio_progress(
    db: AsyncSession,
    user_id: int,
    rows: list[dict],
    show_map: dict[str, int],
    tmdb_ids: dict[str, int],
    conn: MediaServerConnection | None = None,
    *,
    fresh_import: bool = False,
) -> None:
    from core.sync_reconciliation import collecting
    if collecting(user_id):
        return  # The complete snapshot supplies proposals to the shared reconciler.
    from models.tracking import StreamBaseline
    baseline = await db.get(StreamBaseline, conn.id) if conn else None
    previous_progress = {
        (str(row.get('content_id')), row.get('season'), row.get('episode')): row
        for row in (baseline.snapshot or {}).get('records', {}).get('progress', [])
    } if baseline else {}
    movie_tmdb_ids = {
        tmdb_id
        for row in rows
        if str(row.get("content_type") or "").lower() == "movie"
        if (tmdb_id := tmdb_ids.get(str(row.get("content_id") or ""))) is not None
    }
    movies_by_tmdb: dict[int, Media] = {}
    if movie_tmdb_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(Media.media_type == MediaType.movie, Media.tmdb_id.in_(chunk)),
            list(movie_tmdb_ids),
        )
        movies_by_tmdb = {media.tmdb_id: media for media in rows_found if media.tmdb_id is not None}

    show_ids = set(show_map.values())
    episodes_by_key: dict[tuple[int, int, int], Media] = {}
    if show_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(Media.media_type == MediaType.episode, Media.show_id.in_(chunk)),
            list(show_ids),
        )
        episodes_by_key = {
            (media.show_id, media.season_number, media.episode_number): media
            for media in rows_found
            if media.show_id is not None and media.season_number is not None and media.episode_number is not None
        }

    media_rows: list[tuple[dict, Media]] = []
    for row in rows:
        content_id = str(row.get("content_id") or "")
        tmdb_id = tmdb_ids.get(content_id)
        if tmdb_id is None:
            continue
        if str(row.get("content_type") or "").lower() == "movie":
            media = movies_by_tmdb.get(tmdb_id)
        else:
            season = row.get("season")
            episode = row.get("episode")
            show_id = show_map.get(content_id)
            media = (
                episodes_by_key.get((show_id, int(season), int(episode)))
                if show_id is not None and season is not None and episode is not None
                else None
            )
        if media is not None:
            media_rows.append((row, media))

    if not media_rows:
        return

    media_ids = {media.id for _, media in media_rows}
    existing_rows = await _select_in_chunks(
        db,
        lambda chunk: select(PlaybackProgress).where(
            PlaybackProgress.user_id == user_id,
            PlaybackProgress.media_id.in_(chunk),
        ),
        list(media_ids),
    )
    existing = {progress.media_id: progress for progress in existing_rows}

    # Completion removes the resume row and its clock. A slower stream
    # provider may still return the old position, even on an approved pull.
    completed_at = {}
    ids = list(media_ids)
    for offset in range(0, len(ids), _MAX_IN_PARAMS):
        completed_at.update((await db.execute(
            select(WatchEvent.media_id, func.max(WatchEvent.watched_at)).where(
                WatchEvent.user_id == user_id, WatchEvent.completed.is_(True),
                WatchEvent.media_id.in_(ids[offset:offset + _MAX_IN_PARAMS]),
            ).group_by(WatchEvent.media_id)
        )).all())

    for row, media in media_rows:
        if baseline:
            key = (str(row.get('content_id')), row.get('season'), row.get('episode'))
            prior = previous_progress.get(key)
            if prior and all(prior.get(field) == row.get(field)
                             for field in ('position', 'duration', 'last_watched')):
                continue
        try:
            position_ms = max(0, int(row.get("position") or 0))
            duration_ms = max(0, int(row.get("duration") or 0))
        except (TypeError, ValueError):
            continue
        if duration_ms <= 0:
            continue
        progress_percent = min(1.0, position_ms / duration_ms)
        progress = existing.get(media.id)
        provider_at = _nuvio_datetime(row.get('last_watched'))
        if progress:
            if baseline is None or fresh_import:
                # A new connection can fill gaps, but cannot replace local
                # Continue Watching data during its first or full re-import.
                continue
            if conn and not conn.push_playback and progress_percent <= progress.progress_percent:
                continue
            if provider_at is None and progress_percent <= progress.progress_percent:
                continue
            if provider_at and progress.updated_at and provider_at <= progress.updated_at:
                continue
        if 0.05 <= progress_percent < 0.90:
            finished = completed_at.get(media.id)
            if finished and (not provider_at or provider_at <= finished):
                continue
            updated_at = provider_at or datetime.utcnow()
            if progress:
                progress.progress_percent = progress_percent
                progress.progress_seconds = position_ms // 1000
                progress.updated_at = updated_at
            else:
                progress = PlaybackProgress(
                    user_id=user_id,
                    media_id=media.id,
                    progress_percent=progress_percent,
                    progress_seconds=position_ms // 1000,
                    updated_at=updated_at,
                )
                db.add(progress)
                existing[media.id] = progress
        elif progress and conn and conn.push_playback and provider_at:
            await db.delete(progress)
            existing.pop(media.id, None)
    await db.commit()


async def run_nuvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
    full_resync: bool = False,
    *, probe=None, probe_signature=None,
):
    async with _sync_admission.slot(user_id):
        await _run_nuvio_sync(user_id, job_id, movie_limit, show_limit, connection_id, full_resync,
            probe=probe, probe_signature=probe_signature)


async def _run_nuvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
    full_resync: bool = False,
    *, probe=None, probe_signature=None,
):
    logger.info("Starting Nuvio sync for user %s, job %s", user_id, job_id)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, current_step="Pulling from Nuvio",
            ):
                logger.info("Nuvio sync job %s was cancelled before it started - skipping", job_id)
                return

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await settings_store.get_effective_tmdb_key(db, settings)

            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "nuvio",
            )
            if connection_id:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            else:
                conn_query = conn_query.order_by(MediaServerConnection.id.asc()).limit(1)
            conn_result = await db.execute(conn_query)
            conn = conn_result.scalar_one_or_none()
            if not conn or not tmdb_api_key:
                raise RuntimeError("Missing Nuvio connection or TMDB API key")
            from core.connection_imports import onboarding_pending
            if await onboarding_pending(db, conn, require_snapshot=full_resync):
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed, current_step="Waiting for first import",
                    stats={"import_pending": True}, updated_at=datetime.utcnow()))
                await db.commit()
                return


            if full_resync and (movie_limit or show_limit):
                raise RuntimeError("A full Nuvio resync requires an unbounded complete provider snapshot")

            try:
                profile_id = int(conn.server_user_id or "")
            except ValueError:
                raise RuntimeError("Invalid Nuvio profile index")
            if profile_id < 1 or profile_id > 6:
                raise RuntimeError("Invalid Nuvio profile index")

            from core.streaming_clear import pull_blocked_by_clear
            if not full_resync and await pull_blocked_by_clear(db, conn):
                raise RuntimeError("A provider clear is incomplete; retry Clear data or run a full resync before syncing")

            # Supabase refresh tokens rotate; on_refresh persists the replacement
            # the moment it's issued, inside pull_sync_data, before the pull RPCs
            # run â€” a failed pull can no longer strand the connection on a
            # refresh token that's already been redeemed and rejected.
            async def _persist_refresh(refreshed: nuvio.NuvioSession) -> None:
                from sqlalchemy import update
                from sqlalchemy.orm.attributes import set_committed_value

                from db import AsyncSessionLocal
                async with AsyncSessionLocal() as token_db:
                    result = await token_db.execute(update(MediaServerConnection).where(
                        MediaServerConnection.id == conn.id,
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.url == conn.url,
                        MediaServerConnection.server_user_id == conn.server_user_id,
                        MediaServerConnection.token == conn.token,
                    ).values(token=refreshed.refresh_token))
                    if result.rowcount != 1:
                        raise RuntimeError("Nuvio connection profile changed during sync")
                    await token_db.commit()
                set_committed_value(conn, "token", refreshed.refresh_token)

            pull_started_at = datetime.now(timezone.utc).replace(tzinfo=None)
            async with nuvio.connection_lock(conn.id):
                # See core/nuvio.py's connection_lock docstring - conn may
                # have been loaded before another request already rotated
                # this single-use refresh token while this one waited.
                await refresh_stream_connection(db, conn)
                from core.provider_changes import signature
                if probe is None or probe_signature != signature('nuvio', settings, conn) or not probe.usable(conn.token):
                    probe = None
                else:
                    pull_started_at = probe.started_at
                _, data = await nuvio.pull_sync_data(
                    conn.url, conn.token, profile_id, on_refresh=_persist_refresh,
                    categories=nuvio.pull_categories(conn), probe=probe,
                )

            library_records = data["library"] if conn.sync_collection else []
            watched_records = data["watched"] if conn.sync_watched else []
            progress_records = data["progress"] if conn.sync_playback else []
            complete_snapshot = len(data["progress"]) < 200
            if full_resync and not complete_snapshot:
                raise RuntimeError("Nuvio returned the maximum watch-progress page; refusing an incomplete full resync")
            logger.info(
                "Nuvio profile %s (index #%s): pulled %s library, %s watched, "
                "and %s progress records; enabled for this sync: %s library, "
                "%s watched, %s progress",
                conn.server_username or f"#{profile_id}",
                profile_id,
                len(data["library"]),
                len(data["watched"]),
                len(data["progress"]),
                len(library_records),
                len(watched_records),
                len(progress_records),
            )

            all_nuvio_records = [*library_records, *watched_records, *progress_records]
            tmdb_ids = await _resolve_nuvio_tmdb_ids(
                all_nuvio_records,
                db,
                user_id,
                tmdb_api_key,
            )
            normalized_library = [
                normalized
                for record in library_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            unresolved_library_records = len(library_records) - len(normalized_library)
            normalized_watched = [
                normalized
                for record in watched_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        watched=True,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            normalized_progress = [
                normalized
                for record in progress_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            skipped_nuvio_records = len(all_nuvio_records) - (
                len(normalized_library) + len(normalized_watched) + len(normalized_progress)
            )

            if movie_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] == MediaType.movie][:movie_limit],
                    *[entry for entry in normalized_library if entry[0] != MediaType.movie],
                ]
            if show_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] != MediaType.series],
                    *[entry for entry in normalized_library if entry[0] == MediaType.series][:show_limit],
                ]

            series_tmdb_map = {
                str(record.get("content_id")): tmdb_id
                for record in [*library_records, *watched_records, *progress_records]
                if str(record.get("content_type") or "").lower() == "series"
                if (tmdb_id := tmdb_ids.get(str(record.get("content_id") or ""))) is not None
            }
            if series_tmdb_map:
                show_map, show_id_to_tmdb = await sync_shows_batch(
                    series_tmdb_map,
                    db,
                    api_key=tmdb_api_key,
                )
            else:
                show_map, show_id_to_tmdb = {}, {}

            all_entries = [*normalized_library, *normalized_watched, *normalized_progress]
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(total_items=len(all_entries))
            )
            await db.commit()

            stats = {"movies": 0, "series": 0, "episodes": 0, "skipped": skipped_nuvio_records, "errors": 0}
            warnings: list[dict] = []
            new_watched_ids: set[int] = set()
            new_collected_ids: set[int] = set()

            async def sync_group(
                entries: list[tuple[MediaType, dict]],
                media_type: MediaType,
                *,
                sync_collection: bool,
                sync_watched: bool,
            ) -> None:
                items = [item for item_type, item in entries if item_type == media_type]
                if not items:
                    return
                group_warnings = await sync_items(
                    items,
                    media_type,
                    CollectionSource.nuvio,
                    db,
                    stats,
                    user_id,
                    job_id,
                    show_map if media_type == MediaType.episode else {},
                    api_key=tmdb_api_key,
                    show_id_to_tmdb=show_id_to_tmdb if media_type == MediaType.episode else {},
                    sync_collection=sync_collection,
                    sync_watched=sync_watched,
                    sync_ratings=False,
                    new_watched_ids=new_watched_ids,
                    new_collected_ids=new_collected_ids,
                    connection_id=conn.id,
                    snapshot_started_at=pull_started_at,
                    full_resync=full_resync,
                )
                warnings.extend(group_warnings)

            from core.connection_imports import stage_first_snapshot
            reviewing_import = await stage_first_snapshot(
                db, conn, library_records, watched_records, progress_records, tmdb_ids,
                tmdb_api_key, full_resync=full_resync, source_started_at=pull_started_at, complete=complete_snapshot,
            )
            if reviewing_import:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed, current_step="History ready for review",
                    stats={**stats, "import_pending": True, "provider_snapshot_complete": False},
                    updated_at=datetime.utcnow()))
                await db.commit()
                return
            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_library,
                    media_type,
                    sync_collection=not reviewing_import,
                    sync_watched=False,
                )
            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_watched,
                    media_type,
                    sync_collection=False,
                    sync_watched=False,
                )
            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_progress,
                    media_type,
                    sync_collection=False,
                    sync_watched=False,
                )

            if not reviewing_import and conn.sync_watched and watched_records:
                from core.streaming_clear import assert_pull_snapshot_current
                await assert_pull_snapshot_current(
                    db, user_id, conn, pull_started_at, full_resync=full_resync,
                )
                from core.tracking_snapshot import changed_watch_rows_from_source
                history_rows = watched_records if full_resync else await changed_watch_rows_from_source(
                    db, conn, watched_records,
                )
                new_watched_ids.update(
                    await _apply_nuvio_watch_history(
                        db,
                        user_id,
                        history_rows,
                        show_map,
                        tmdb_ids,
                        include_unknown_dates=True,
                        sync_playback=conn.sync_playback,
                        episode_state_only=not full_resync,
                    )
                )

            if progress_records and not reviewing_import:
                from core.streaming_clear import assert_pull_snapshot_current
                await assert_pull_snapshot_current(
                    db, user_id, conn, pull_started_at, full_resync=full_resync,
                )
                await _apply_nuvio_progress(
                    db, user_id, progress_records, show_map, tmdb_ids, conn,
                    fresh_import=full_resync,
                )

            complete_library_source_ids = (
                {str(item["Id"]) for _, item in normalized_library}
                if conn.sync_collection
                and not unresolved_library_records
                and not movie_limit
                and not show_limit
                and not full_resync
                else None
            )
            from core.streaming_clear import assert_pull_snapshot_current
            await assert_pull_snapshot_current(
                db, user_id, conn, pull_started_at, full_resync=full_resync,
            )
            removed_collected_ids = await _remove_stream_collection_sources(
                db,
                user_id,
                conn.id,
                source=CollectionSource.nuvio,
                removed_ids=set(),
                complete_snapshot_source_ids=complete_library_source_ids,
            )
            # Release the user-row gate only after the source-specific removals
            # commit. Clear jobs acquire this lock before taking a provider lock.
            await db.commit()

            if not reviewing_import and (new_collected_ids or removed_collected_ids) and not full_resync:
                # Commit local truth before attempting any external write.
                await db.commit()
                await outbound_sync.fan_out_streaming_library(
                    db,
                    user_id,
                    conn.id,
                    new_collected_ids=new_collected_ids,
                    removed_collected_ids=removed_collected_ids,
                    api_key=tmdb_api_key,
                )

            changed_media_ids = set(new_collected_ids) | set(removed_collected_ids)
            if not reviewing_import and (conn.sync_playback or conn.sync_watched or conn.sync_collection or getattr(conn, "sync_favorites", False) or full_resync) and not stats['errors']:
                from core.tracking_snapshot import observe_stream_snapshot
                removed_watch_ids = set()
                propagated_watch_ids = await observe_stream_snapshot(
                    db, conn, library_records, watched_records, progress_records, tmdb_ids,
                    complete=complete_snapshot,
                    sync_playback=conn.sync_playback,
                    sync_watched=conn.sync_watched,
                    removed_watched_ids=removed_watch_ids,
                    fresh_import=full_resync,
                    source_started_at=pull_started_at,
                    changed_media_ids=changed_media_ids,
                    cw_visibility=data.get("cw_visibility"),
                )
                if (propagated_watch_ids or removed_watch_ids) and not full_resync:
                    from core.pull_propagation import propagate_media_server_pull
                    await propagate_media_server_pull(
                        db, conn=conn, watched_ids=propagated_watch_ids, ratings={},
                        removed_watched_ids=removed_watch_ids,
                    )
                if not full_resync:
                    from core.stream_actions import dispatch_stream_actions
                    await dispatch_stream_actions(db, user_id)
            if not reviewing_import and not full_resync:
                from core.streaming_library import retry_pending_library_deliveries
                await retry_pending_library_deliveries(db, user_id, conn.id)

            # Tracking/watch changes remain local until their own confirmation rules
            # allow export. Verified streaming-library deltas are mirrored separately.
            stats["succeeded"] = len(changed_media_ids)
            stats["failed"] = stats["errors"]
            stats["provider_snapshot_complete"] = complete_snapshot and (not conn.sync_playback or all(
                adapter.platform in data.get("cw_visibility", {}) for adapter in nuvio.SETTINGS_ADAPTERS
            ))
            warnings = await _stamp_matched_show_warnings(db, user_id, warnings)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.completed,
                    stats=stats,
                    warnings=warnings or None,
                    updated_at=func.now(),
                )
            )
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
            logger.info("Nuvio sync job %s completed. Stats: %s", job_id, stats)
        except SyncCancelled:
            logger.info("Nuvio sync job %s cancelled", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now())
            )
            await db.commit()
        except Exception as exc:
            logger.exception("Nuvio sync job %s failed", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.failed, error_message=str(exc)[:900])
            )
            await db.commit()


def _stremio_valid_content_id(content_id: object) -> bool:
    value = str(content_id or "")
    return bool(re.fullmatch(r"tt\d+", value, flags=re.IGNORECASE)) or _parse_nuvio_tmdb_id(value) is not None


def _stremio_series_imdb_id(item: dict) -> str | None:
    """Cinemeta only understands IMDb ids, but a series' own `_id` may be a
    tmdb:<id> catalog id (e.g. items added via a TMDB-based addon). Episode
    identifiers embedded in state always carry the IMDb-prefixed episode id
    regardless of the catalog the series was added from, so fall back to
    those to find an IMDb id to key the Cinemeta lookup by."""
    content_id = str(item.get("_id") or "")
    if re.fullmatch(r"tt\d+", content_id, flags=re.IGNORECASE):
        return content_id
    state = item.get("state") if isinstance(item.get("state"), dict) else {}
    candidates = [str(state.get("video_id") or "")]
    watched = str(state.get("watched") or "")
    if watched:
        candidates.append(watched.rsplit(":", 2)[0])
    for candidate in candidates:
        imdb_id = candidate.split(":", 1)[0]
        if re.fullmatch(r"tt\d+", imdb_id, flags=re.IGNORECASE):
            return imdb_id
    return None


async def _stremio_records(
    items: list[dict],
) -> tuple[list[dict], list[dict], list[dict], set[str]]:
    records = [
        item
        for item in items
        if str(item.get("type") or "") in ("movie", "series")
        and _stremio_valid_content_id(item.get("_id"))
    ]
    removed_ids = {
        str(item.get("_id"))
        for item in items
        if item.get("removed") and _stremio_valid_content_id(item.get("_id"))
    }
    series_needing_meta = [
        item
        for item in records
        if item.get("type") == "series"
        and (
            (item.get("state") or {}).get("watched")
            or (item.get("state") or {}).get("video_id")
        )
    ]
    series_imdb_ids = {
        str(item["_id"]): imdb_id
        for item in series_needing_meta
        if (imdb_id := _stremio_series_imdb_id(item)) is not None
    }
    metas = await stremio.get_series_metadata(set(series_imdb_ids.values()))

    library_records: list[dict] = []
    watched_records: list[dict] = []
    progress_records: list[dict] = []
    for item in records:
        content_id = str(item["_id"])
        content_type = str(item["type"])
        title = str(item.get("name") or content_id)
        state = item.get("state") if isinstance(item.get("state"), dict) else {}
        base = {
            "content_id": content_id,
            "content_type": content_type,
            "title": title,
            "modified_at": item.get("_mtime"),
        }
        if not item.get("removed") and not item.get("temp"):
            library_records.append(base)
        last_watched = stremio_payloads.epoch_ms(state.get("lastWatched"))
        try:
            watched_time = max(0, int(state.get("timeWatched") or 0))
        except (TypeError, ValueError, OverflowError):
            watched_time = 0

        if content_type == "movie":
            try:
                times_watched = int(state.get("timesWatched") or 0)
            except (TypeError, ValueError):
                times_watched = 0
            if times_watched > 0:
                watched_records.append({**base, "watched_at": last_watched})
            try:
                position = int(state.get("timeOffset") or 0)
                duration = int(state.get("duration") or 0)
            except (TypeError, ValueError):
                position = duration = 0
            if (position > 0 or watched_time > 0) and duration > 0:
                progress_records.append(
                    {
                        **base,
                        "position": position,
                        "watched_time": watched_time,
                        "duration": duration,
                        "last_watched": last_watched,
                    }
                )
            continue

        videos = stremio_payloads.sorted_videos(metas.get(series_imdb_ids.get(content_id, content_id), {}))
        video_ids = [str(video["id"]) for video in videos]
        watched_ids = stremio.decode_watched_bitfield(state.get("watched"), video_ids)
        current_video_id = str(state.get("video_id") or "")
        for video in videos:
            video_id = str(video["id"])
            if video_id not in watched_ids:
                continue
            parts = stremio_payloads.video_parts(video)
            if parts is None:
                continue
            season, episode = parts
            watched_records.append(
                {
                    **base,
                    "title": str(video.get("name") or title),
                    "season": season,
                    "episode": episode,
                    "watched_at": last_watched,
                    "date_shared": video_id != current_video_id,
                }
            )

        current_video = next(
            (video for video in videos if str(video.get("id")) == current_video_id),
            {"id": current_video_id},
        )
        current_parts = stremio_payloads.video_parts(current_video)
        try:
            position = int(state.get("timeOffset") or 0)
            duration = int(state.get("duration") or 0)
        except (TypeError, ValueError):
            position = duration = 0
        # Stremio can retain a stale timeOffset after the same episode has
        # already been marked watched. That offset is historical residue, not
        # active Continue Watching progress, so it must not recreate Watching.
        native_next = position == 1 and watched_time == 0 and last_watched is not None
        replaying_episode = (0 < watched_time < duration * 0.9 and 0 < position < duration * 0.9
                             and not state.get('flaggedWatched'))
        if (current_parts and duration > 0 and (position > 0 or watched_time > 0)
                and (current_video_id not in watched_ids or native_next or replaying_episode)):
            season, episode = current_parts
            progress_records.append(
                {
                    **base,
                    "title": str(current_video.get("name") or title),
                    "season": season,
                    "episode": episode,
                    "position": position,
                    "watched_time": watched_time,
                    "duration": duration,
                    "last_watched": last_watched,
                    "synthetic_resume": native_next,
                }
            )
    return library_records, watched_records, progress_records, removed_ids


async def _remove_stream_collection_sources(
    db: AsyncSession,
    user_id: int,
    connection_id: int,
    *,
    source: CollectionSource,
    removed_ids: set[str],
    complete_snapshot_source_ids: set[str] | None,
) -> set[int]:
    """Remove membership proven absent for this exact source connection."""
    result = await db.execute(
        select(CollectionFile, Collection.media_id)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .where(
            Collection.user_id == user_id,
            CollectionFile.source == source,
            CollectionFile.connection_id == connection_id,
        )
    )
    removed_media_ids: set[int] = set()
    expected = complete_snapshot_source_ids
    explicit = {f"{connection_id}:{content_id}" for content_id in removed_ids}
    from core.sync_reconciliation import collecting
    state = collecting(user_id)
    if state:
        state.collection_removals.append((connection_id, source, explicit, expected))
        return {media_id for row, media_id in result.all()
                if row.source_id in explicit or (expected is not None and row.source_id not in expected)}
    for collection_file, media_id in result.all():
        should_remove = collection_file.source_id in explicit
        if expected is not None and collection_file.source_id not in expected:
            should_remove = True
        if not should_remove:
            continue
        collection_id = collection_file.collection_id
        await db.delete(collection_file)
        await db.flush()
        remaining = await db.execute(
            select(func.count(CollectionFile.id)).where(
                CollectionFile.collection_id == collection_id
            )
        )
        if remaining.scalar_one() == 0:
            collection = await db.get(Collection, collection_id)
            if collection:
                await db.delete(collection)
                removed_media_ids.add(media_id)
    return removed_media_ids


async def _remove_stremio_collection_sources(
    db: AsyncSession,
    user_id: int,
    connection_id: int,
    *,
    removed_ids: set[str],
    complete_snapshot_ids: set[str] | None,
) -> set[int]:
    """Compatibility wrapper for Stremio's connection-prefixed source IDs."""
    expected = (
        {f"{connection_id}:{content_id}" for content_id in complete_snapshot_ids}
        if complete_snapshot_ids is not None
        else None
    )
    return await _remove_stream_collection_sources(
        db,
        user_id,
        connection_id,
        source=CollectionSource.stremio,
        removed_ids=removed_ids,
        complete_snapshot_source_ids=expected,
    )


async def _pull_stremio_items(
    conn: MediaServerConnection,
    *,
    full_resync: bool,
    probe=None,
) -> tuple[list[dict], bool, datetime]:
    started_at = datetime.now(timezone.utc).replace(tzinfo=None)
    complete_snapshot = full_resync or getattr(conn, "sync_favorites", False) or not conn.stremio_full_sync_done or conn.stremio_pull_cursor_at is None
    if complete_snapshot:
        return await stremio.datastore_get(conn.token, all_items=True), True, started_at

    cutoff = conn.stremio_pull_cursor_at - timedelta(minutes=5)
    meta = probe.metadata if probe else await stremio.datastore_meta(conn.token)
    changed_ids = []
    for row in meta:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        item_id = str(row[0] or "")
        modified_at = _nuvio_datetime(stremio_payloads.epoch_ms(row[1]))
        if item_id and modified_at is not None and modified_at >= cutoff:
            changed_ids.append(item_id)
    items = await stremio.datastore_get(conn.token, ids=changed_ids) if changed_ids else []
    return items, False, probe.started_at if probe else started_at


async def run_stremio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
    full_resync: bool = False,
    *, probe=None, probe_signature=None,
) -> None:
    async with _sync_admission.slot(user_id):
        await _run_stremio_sync(
            user_id,
            job_id,
            movie_limit,
            show_limit,
            connection_id,
            full_resync,
            probe=probe, probe_signature=probe_signature,
        )


async def _run_stremio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
    full_resync: bool = False,
    *, probe=None, probe_signature=None,
) -> None:
    logger.info("Starting Stremio sync for user %s, job %s", user_id, job_id)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, current_step="Pulling from Stremio",
            ):
                logger.info("Stremio sync job %s was cancelled before it started - skipping", job_id)
                return
            settings_result = await db.execute(
                select(UserSettings).where(UserSettings.user_id == user_id)
            )
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await settings_store.get_effective_tmdb_key(db, settings)
            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "stremio",
            )
            if connection_id:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            conn = (await db.execute(conn_query.limit(1))).scalar_one_or_none()
            if not conn or not tmdb_api_key:
                raise RuntimeError("Missing Stremio connection or TMDB API key")
            from core.connection_imports import onboarding_pending
            if await onboarding_pending(db, conn, require_snapshot=full_resync):
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed, current_step="Waiting for first import",
                    stats={"import_pending": True}, updated_at=datetime.utcnow()))
                await db.commit()
                return


            if full_resync and (movie_limit or show_limit):
                raise RuntimeError("A full Stremio resync requires an unbounded complete provider snapshot")

            from core.streaming_clear import pull_blocked_by_clear
            if not full_resync and await pull_blocked_by_clear(db, conn):
                raise RuntimeError("A provider clear is incomplete; retry Clear data or run a full resync before syncing")

            async with stremio.connection_lock(conn.id):
                await refresh_stream_connection(db, conn)
                from core.provider_changes import signature
                if probe is not None and probe_signature != signature('stremio', settings, conn):
                    probe = None
                items, complete_snapshot, pull_started_at = await _pull_stremio_items(
                    conn,
                    full_resync=full_resync,
                    probe=probe,
                )
            library_records, watched_records, progress_records, removed_ids = await _stremio_records(items)
            if full_resync:
                removed_ids = set()
            if not conn.sync_collection:
                library_records = []
                removed_ids = set()
            if not conn.sync_watched:
                watched_records = []
            if not conn.sync_playback:
                progress_records = []

            all_records = [*library_records, *watched_records, *progress_records]
            tmdb_ids = await _resolve_nuvio_tmdb_ids(
                all_records,
                db,
                user_id,
                tmdb_api_key,
                source=CollectionSource.stremio,
            )
            normalized_library = [
                normalized
                for record in library_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        conn.id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
            ]
            normalized_watched = [
                normalized
                for record in watched_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        conn.id,
                        watched=True,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
            ]
            normalized_progress = [
                normalized
                for record in progress_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        conn.id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
            ]
            if movie_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] == MediaType.movie][:movie_limit],
                    *[entry for entry in normalized_library if entry[0] != MediaType.movie],
                ]
            if show_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] != MediaType.series],
                    *[entry for entry in normalized_library if entry[0] == MediaType.series][:show_limit],
                ]

            series_tmdb_map = {
                str(record["content_id"]): tmdb_ids[str(record["content_id"])]
                for record in all_records
                if record.get("content_type") == "series"
                and str(record.get("content_id")) in tmdb_ids
            }
            show_map, show_id_to_tmdb = (
                await sync_shows_batch(series_tmdb_map, db, api_key=tmdb_api_key)
                if series_tmdb_map
                else ({}, {})
            )
            all_entries = [*normalized_library, *normalized_watched, *normalized_progress]
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(total_items=len(all_entries))
            )
            await db.commit()

            stats = {"movies": 0, "series": 0, "episodes": 0, "skipped": 0, "errors": 0}
            warnings: list[dict] = []
            new_watched_ids: set[int] = set()
            new_collected_ids: set[int] = set()

            async def sync_group(
                entries: list[tuple[MediaType, dict]],
                media_type: MediaType,
                *,
                sync_collection: bool,
            ) -> None:
                group = [item for item_type, item in entries if item_type == media_type]
                if not group:
                    return
                warnings.extend(
                    await sync_items(
                        group,
                        media_type,
                        CollectionSource.stremio,
                        db,
                        stats,
                        user_id,
                        job_id,
                        show_map if media_type == MediaType.episode else {},
                        api_key=tmdb_api_key,
                        show_id_to_tmdb=show_id_to_tmdb if media_type == MediaType.episode else {},
                        sync_collection=sync_collection,
                        sync_watched=False,
                        sync_ratings=False,
                        new_watched_ids=new_watched_ids,
                        new_collected_ids=new_collected_ids,
                        connection_id=conn.id,
                        snapshot_started_at=pull_started_at,
                        full_resync=full_resync,
                    )
                )

            from core.connection_imports import stage_first_snapshot
            reviewing_import = await stage_first_snapshot(
                db, conn, library_records, watched_records, progress_records, tmdb_ids,
                tmdb_api_key, full_resync=full_resync, source_started_at=pull_started_at, complete=complete_snapshot,
            )
            if reviewing_import:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed, current_step="History ready for review",
                    stats={**stats, "import_pending": True, "provider_snapshot_complete": False},
                    updated_at=datetime.utcnow()))
                await db.commit()
                return
            if getattr(conn, "sync_favorites", False) and complete_snapshot:
                from core.favorite_sync import pull_love
                stats["favorites"] = await pull_love(db, conn, items, tmdb_api_key)
            for media_type in (MediaType.movie, MediaType.series):
                await sync_group(normalized_library, media_type, sync_collection=not reviewing_import)
            for media_type in (MediaType.movie, MediaType.episode):
                await sync_group(normalized_watched, media_type, sync_collection=False)
                await sync_group(normalized_progress, media_type, sync_collection=False)

            if not reviewing_import and conn.sync_watched and watched_records:
                from core.streaming_clear import assert_pull_snapshot_current
                await assert_pull_snapshot_current(
                    db, user_id, conn, pull_started_at, full_resync=full_resync,
                )
                from core.tracking_snapshot import changed_watch_rows_from_source
                history_rows = watched_records if full_resync else await changed_watch_rows_from_source(
                    db, conn, watched_records,
                )
                new_watched_ids.update(
                    await _apply_nuvio_watch_history(
                        db,
                        user_id,
                        history_rows,
                        show_map,
                        tmdb_ids,
                        include_unknown_dates=True,
                        sync_playback=conn.sync_playback,
                        dedupe_by_media_id_only=True,
                    )
                )
            if progress_records and not reviewing_import:
                from core.streaming_clear import assert_pull_snapshot_current
                await assert_pull_snapshot_current(
                    db, user_id, conn, pull_started_at, full_resync=full_resync,
                )
                await _apply_nuvio_progress(
                    db, user_id, progress_records, show_map, tmdb_ids, conn,
                    fresh_import=full_resync,
                )

            complete_snapshot_ids = (
                {str(record["content_id"]) for record in library_records}
                if not reviewing_import and complete_snapshot and conn.sync_collection and not full_resync
                else None
            )
            from core.streaming_clear import assert_pull_snapshot_current
            await assert_pull_snapshot_current(
                db, user_id, conn, pull_started_at, full_resync=full_resync,
            )
            removed_collected_ids = await _remove_stremio_collection_sources(
                db,
                user_id,
                conn.id,
                removed_ids=removed_ids,
                complete_snapshot_ids=complete_snapshot_ids,
            )
            await db.commit()
            if not reviewing_import and (new_collected_ids or removed_collected_ids) and not full_resync:
                # Commit local truth before attempting any external write.
                await db.commit()
                await outbound_sync.fan_out_streaming_library(
                    db,
                    user_id,
                    conn.id,
                    new_collected_ids=new_collected_ids,
                    removed_collected_ids=removed_collected_ids,
                    api_key=tmdb_api_key,
                )
            changed_media_ids = set(new_collected_ids) | set(removed_collected_ids)
            if not reviewing_import and (conn.sync_playback or conn.sync_watched or conn.sync_collection or getattr(conn, "sync_favorites", False) or full_resync) and not stats['errors']:
                from core.tracking_snapshot import observe_stream_snapshot
                removed_watch_ids = set()
                propagated_watch_ids = await observe_stream_snapshot(
                    db, conn, library_records, watched_records, progress_records, tmdb_ids,
                    complete=complete_snapshot, touched={str(item['_id']) for item in items},
                    sync_playback=conn.sync_playback,
                    sync_watched=conn.sync_watched,
                    removed_watched_ids=removed_watch_ids,
                    fresh_import=full_resync,
                    source_started_at=pull_started_at,
                    changed_media_ids=changed_media_ids,
                )
                if (propagated_watch_ids or removed_watch_ids) and not full_resync:
                    from core.pull_propagation import propagate_media_server_pull
                    await propagate_media_server_pull(
                        db, conn=conn, watched_ids=propagated_watch_ids, ratings={},
                        removed_watched_ids=removed_watch_ids,
                    )
                if not full_resync:
                    from core.stream_actions import dispatch_stream_actions
                    await dispatch_stream_actions(db, user_id)
            if not reviewing_import and not full_resync:
                from core.streaming_library import retry_pending_library_deliveries
                await retry_pending_library_deliveries(db, user_id, conn.id)
            # Tracking/watch changes remain local until their own confirmation rules
            # allow export. Verified streaming-library deltas are mirrored separately.
            if not reviewing_import:
                conn.stremio_pull_cursor_at = pull_started_at
                conn.stremio_full_sync_done = True
            stats["succeeded"] = len(changed_media_ids)
            stats["failed"] = stats["errors"]
            warnings = await _stamp_matched_show_warnings(db, user_id, warnings)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.completed,
                    stats=stats,
                    warnings=warnings or None,
                    updated_at=func.now(),
                )
            )
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
        except Exception as exc:
            logger.exception("Stremio sync job %s failed", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.failed, error_message=str(exc)[:900])
            )
            await db.commit()


async def _apply_arvio_watched_movie(
    db: AsyncSession,
    user_id: int,
    item: dict[str, Any] | int | str,
    tmdb_api_key: str | None,
) -> bool:
    if isinstance(item, (int, str)):
        item = {"tmdbId": item}
    elif not isinstance(item, dict):
        return False

    tmdb_id_raw = item.get("tmdbId") or item.get("tmdb_id") or item.get("id")
    if not tmdb_id_raw:
        return False
    try:
        tmdb_id = int(tmdb_id_raw)
    except (TypeError, ValueError):
        return False

    # updatedAt (in addition to updatedAtMs) matters here now too: a completed
    # continue-watching movie routed in via _apply_arvio_playback_progress's
    # high-completion branch may only carry that field, same as the episode
    # version of this fallback chain below.
    watched_at = arvio_payloads.parse_timestamp(item.get("watchedAt") or item.get("timestamp") or item.get("updatedAtMs") or item.get("updatedAt"))

    result = await db.execute(
        select(Media).where(
            Media.tmdb_id == tmdb_id,
            Media.media_type == MediaType.movie,
        )
    )
    media = result.scalars().first()
    if not media:
        title = str(item.get("title") or f"Movie {tmdb_id}")
        media = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
        db.add(media)
        await db.flush()
        if tmdb_api_key:
            await enrich_media(media, api_key=tmdb_api_key)

    window_minutes = await get_dedup_window_minutes(db, user_id)
    from core.watch_dates import inferred_watch_datetime, reconcile_inferred_watch_date
    if watched_at is not None and await reconcile_inferred_watch_date(db, user_id, media.id, watched_at):
        return False
    existing = await find_duplicate_watch_event(db, user_id, media.id, watched_at, window_minutes)
    if not existing:
        event = WatchEvent(
            user_id=user_id,
            media_id=media.id,
            completed=True,
            watched_at=watched_at or inferred_watch_datetime(),
            date_inferred=watched_at is None,
        )
        add_watch_event(db, event)
        await db.commit()
        return True
    return False


async def _apply_arvio_watched_episode(
    db: AsyncSession,
    user_id: int,
    item: dict[str, Any] | int | str,
    tmdb_api_key: str | None,
) -> bool:
    info = arvio_payloads.parse_episode_info(item)
    if not info:
        return False

    show_tmdb_id, season, episode = info

    watched_at = None
    if isinstance(item, dict):
        watched_at = arvio_payloads.parse_timestamp(item.get("watchedAt") or item.get("timestamp") or item.get("updatedAtMs") or item.get("updatedAt"))

    show_res = await db.execute(select(Show).where(Show.tmdb_id == show_tmdb_id))
    show = show_res.scalars().first()
    if not show:
        show_title = f"Show {show_tmdb_id}"
        if isinstance(item, dict):
            show_title = str(item.get("title") or item.get("showTitle") or item.get("seriesTitle") or show_title)
        show = Show(tmdb_id=show_tmdb_id, title=show_title)
        db.add(show)
        await db.flush()

    ep_res = await db.execute(
        select(Media).where(
            Media.show_id == show.id,
            Media.season_number == season,
            Media.episode_number == episode,
            Media.media_type == MediaType.episode,
        )
    )
    media = ep_res.scalars().first()
    if not media:
        ep_title = f"S{season:02d}E{episode:02d}"
        if isinstance(item, dict):
            ep_title = str(item.get("episodeTitle") or item.get("title") or ep_title)
        media = Media(
            show_id=show.id,
            season_number=season,
            episode_number=episode,
            media_type=MediaType.episode,
            title=ep_title,
        )
        db.add(media)
        await db.flush()
        if tmdb_api_key:
            await enrich_media(media, api_key=tmdb_api_key)

    window_minutes = await get_dedup_window_minutes(db, user_id)
    from core.watch_dates import inferred_watch_datetime, reconcile_inferred_watch_date
    if watched_at is not None and await reconcile_inferred_watch_date(db, user_id, media.id, watched_at):
        return False
    existing = await find_duplicate_watch_event(db, user_id, media.id, watched_at, window_minutes)
    if not existing:
        event = WatchEvent(
            user_id=user_id,
            media_id=media.id,
            completed=True,
            watched_at=watched_at or inferred_watch_datetime(),
            date_inferred=watched_at is None,
        )
        add_watch_event(db, event)
        await db.commit()
        return True
    return False


async def _apply_arvio_playback_progress(
    db: AsyncSession,
    user_id: int,
    item: dict[str, Any] | int | str,
    tmdb_api_key: str | None,
) -> bool:
    if isinstance(item, str):
        try:
            item = json.loads(item)
        except json.JSONDecodeError:
            return False
    if not isinstance(item, dict):
        return False

    media_type_str = str(item.get("mediaType") or "").upper()
    progress_val = item.get("progress", 0)
    try:
        progress_pct = float(progress_val)
        if progress_pct <= 1.0 and progress_pct > 0:
            progress_pct *= 100.0
    except (TypeError, ValueError):
        progress_pct = 0.0

    is_completed = item.get("completed") is True or progress_pct >= 85.0

    if is_completed:
        ep_info = arvio_payloads.parse_episode_info(item)
        if ep_info:
            return await _apply_arvio_watched_episode(db, user_id, item, tmdb_api_key)
        else:
            return await _apply_arvio_watched_movie(db, user_id, item, tmdb_api_key)

    if progress_pct < 1.0:
        return False

    pos_sec = item.get("resumePositionSeconds") or item.get("positionSeconds") or item.get("position")
    dur_sec = item.get("durationSeconds") or item.get("duration")

    try:
        position_seconds = float(pos_sec) if pos_sec is not None else 0.0
    except (TypeError, ValueError):
        position_seconds = 0.0

    try:
        duration_seconds = float(dur_sec) if dur_sec is not None else 0.0
    except (TypeError, ValueError):
        duration_seconds = 0.0

    if position_seconds <= 0 and duration_seconds > 0 and progress_pct > 0:
        position_seconds = (progress_pct / 100.0) * duration_seconds

    updated_at = arvio_payloads.parse_timestamp(item.get("updatedAtMs") or item.get("updatedAt")) or datetime.now(timezone.utc).replace(tzinfo=None)

    season_raw = item.get("season")
    episode_raw = item.get("episode")
    is_episode = (
        media_type_str in ("TV", "EPISODE", "SERIES")
        or (season_raw is not None and episode_raw is not None)
        or arvio_payloads.parse_episode_info(item) is not None
    )

    media: Media | None = None
    if is_episode:
        ep_info = arvio_payloads.parse_episode_info(item)
        if not ep_info:
            return False
        show_tmdb_id, season, episode = ep_info

        show_res = await db.execute(select(Show).where(Show.tmdb_id == show_tmdb_id))
        show = show_res.scalars().first()
        if not show:
            show_title = str(item.get("seriesTitle") or item.get("title") or f"Show {show_tmdb_id}")
            show = Show(tmdb_id=show_tmdb_id, title=show_title)
            db.add(show)
            await db.flush()

        ep_res = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.season_number == season,
                Media.episode_number == episode,
                Media.media_type == MediaType.episode,
            )
        )
        media = ep_res.scalars().first()
        if not media:
            ep_title = str(item.get("episodeTitle") or item.get("title") or f"S{season:02d}E{episode:02d}")
            media = Media(
                show_id=show.id,
                season_number=season,
                episode_number=episode,
                media_type=MediaType.episode,
                title=ep_title,
            )
            db.add(media)
            await db.flush()
            if tmdb_api_key:
                await enrich_media(media, api_key=tmdb_api_key)
    else:
        tmdb_raw = item.get("tmdbId") or item.get("tmdb_id") or item.get("id")
        if not tmdb_raw:
            return False
        try:
            tmdb_id = int(tmdb_raw)
        except (TypeError, ValueError):
            return False

        m_res = await db.execute(
            select(Media).where(
                Media.tmdb_id == tmdb_id,
                Media.media_type == MediaType.movie,
            )
        )
        media = m_res.scalars().first()
        if not media:
            title = str(item.get("title") or f"Movie {tmdb_id}")
            media = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
            db.add(media)
            await db.flush()
            if tmdb_api_key:
                await enrich_media(media, api_key=tmdb_api_key)

    if not media:
        return False

    from core.sync_reconciliation import collect_raw_progress
    if await collect_raw_progress(db, user_id, media.id, int(position_seconds), progress_pct,
                                  arvio_payloads.parse_timestamp(item.get("updatedAtMs") or item.get("updatedAt"))):
        return True
    pp_res = await db.execute(
        select(PlaybackProgress).where(
            PlaybackProgress.user_id == user_id,
            PlaybackProgress.media_id == media.id,
        )
    )
    pp = pp_res.scalars().first()
    if not pp:
        pp = PlaybackProgress(
            user_id=user_id,
            media_id=media.id,
            progress_seconds=int(position_seconds),
            progress_percent=progress_pct,
            updated_at=updated_at,
        )
        db.add(pp)
    else:
        pp.progress_seconds = int(position_seconds)
        pp.progress_percent = progress_pct
        pp.updated_at = updated_at

    await db.commit()
    return True


async def run_arvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
) -> None:
    async with _sync_admission.slot(user_id):
        await _run_arvio_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_arvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
) -> None:
    logger.info("Starting ARVIO sync for user %s, job %s", user_id, job_id)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, updated_at=func.now(),
            ):
                logger.info("ARVIO sync job %s was cancelled before it started - skipping", job_id)
                return

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await settings_store.get_effective_tmdb_key(db, settings)

            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "arvio",
            )
            if connection_id:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            else:
                conn_query = conn_query.order_by(MediaServerConnection.id.asc()).limit(1)
            conn_result = await db.execute(conn_query)
            conn = conn_result.scalar_one_or_none()
            if not conn:
                raise RuntimeError("Missing ARVIO connection")

            profile_id = str(conn.server_user_id) if conn.server_user_id is not None else ""
            if not profile_id:
                # validate_connection redeems (rotates) conn.token, so the
                # resulting session must be persisted here - discarding it
                # would leave conn.token pointing at an already-used
                # token, breaking the pull_sync_data call below.
                async with arvio.connection_lock(conn.id):
                    await db.refresh(conn)
                    session, profiles = await arvio.validate_connection(conn.url, conn.token)
                    conn.token = session.refresh_token
                    if not profiles:
                        await db.commit()
                        raise RuntimeError("ARVIO connection returned no profiles")
                    profile_id = str(profiles[0]["id"])
                    conn.server_user_id = profile_id
                    await db.commit()

            async def _persist_refresh(refreshed: arvio.ArvioSession) -> None:
                conn.token = refreshed.refresh_token
                await db.commit()

            async with arvio.connection_lock(conn.id):
                # See core/nuvio.py's connection_lock docstring - conn may
                # have been loaded before another request already rotated
                # this single-use refresh token while this one waited.
                await db.refresh(conn)
                session, sync_data = await arvio.pull_sync_data(
                    conn.url,
                    conn.token,
                    profile_id,
                    on_refresh=_persist_refresh,
                )
                conn.token = session.refresh_token
                await db.commit()

            watched_movies = sync_data.get("watched_movies", [])
            watched_episodes = sync_data.get("watched_episodes", [])
            progress_items = sync_data.get("progress", [])

            total_items = len(watched_movies) + len(watched_episodes) + len(progress_items)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(total_items=total_items, updated_at=func.now())
            )
            await db.commit()

            processed = 0

            if conn.sync_watched:
                for movie_item in watched_movies:
                    await raise_if_cancelled(db, job_id)
                    await _apply_arvio_watched_movie(db, user_id, movie_item, tmdb_api_key)
                    processed += 1
                    if processed % 10 == 0:
                        await db.execute(
                            update(SyncJob)
                            .where(SyncJob.id == job_id)
                            .values(processed_items=processed, updated_at=func.now())
                        )
                        await db.commit()

                for ep_item in watched_episodes:
                    await raise_if_cancelled(db, job_id)
                    await _apply_arvio_watched_episode(db, user_id, ep_item, tmdb_api_key)
                    processed += 1
                    if processed % 10 == 0:
                        await db.execute(
                            update(SyncJob)
                            .where(SyncJob.id == job_id)
                            .values(processed_items=processed, updated_at=func.now())
                        )
                        await db.commit()

            if conn.sync_playback:
                for cw_item in progress_items:
                    await raise_if_cancelled(db, job_id)
                    await _apply_arvio_playback_progress(db, user_id, cw_item, tmdb_api_key)
                    processed += 1
                    if processed % 10 == 0:
                        await db.execute(
                            update(SyncJob)
                            .where(SyncJob.id == job_id)
                            .values(processed_items=processed, updated_at=func.now())
                        )
                        await db.commit()

            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.completed,
                    processed_items=processed,
                    updated_at=func.now(),
                )
            )
            await db.commit()
            from core.sync_reconciliation import collecting
            if collecting(user_id):
                from core.media_server_reconciliation import record_media_server_import
                await record_media_server_import(db, conn, {"watched": len(watched_movies)+len(watched_episodes),
                    "progress": len(progress_items)}, complete=True)
                await db.commit()
            logger.info("ARVIO sync completed for user %s, job %s: movies=%s episodes=%s cw=%s", user_id, job_id, len(watched_movies), len(watched_episodes), len(progress_items))

        except SyncCancelled:
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.cancelled, updated_at=func.now())
            )
            await db.commit()
            logger.info("ARVIO sync job %s cancelled", job_id)
        except Exception as exc:
            logger.error("ARVIO sync job %s failed: %s", job_id, exc, exc_info=True)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.failed,
                    error_message=str(exc)[:900],
                    updated_at=func.now(),
                )
            )
            await db.commit()


WATCHED_LOOKUP_FAILED_REASON = (
    "Not found on this server - no matching library item for this watch"
)
