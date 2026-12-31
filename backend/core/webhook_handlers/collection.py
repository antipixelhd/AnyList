# ruff: noqa: F401,F821
"""Webhook collection and enrichment helpers."""

from . import _shared

globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

async def _ensure_collection_entry(
    db: AsyncSession,
    user_id: int,
    media_id: int,
    source: CollectionSource,
    source_id: str,
    quality: dict = None,
    connection_id: int | None = None,
) -> bool:
    """Ensures a Collection + CollectionFile entry exists for the user, creating or updating as needed.

    Returns True when this call created the CollectionFile (the item is new to
    that source), False when it already existed."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    if not quality:
        quality = {}

    # collection_files.connection_id is FK'd to media_server_connections. A
    # caller can hand us an id that isn't one (a ScrobbleConnection id, or a
    # since-deleted connection a webhook is still pointed at) - link to NULL
    # rather than letting the INSERT FK-crash and roll back the whole webhook,
    # taking the watch event and session-close with it (#339).
    if connection_id is not None:
        exists = await db.execute(
            select(MediaServerConnection.id).where(
                MediaServerConnection.id == connection_id,
                MediaServerConnection.user_id == user_id,
            )
        )
        if exists.scalar_one_or_none() is None:
            connection_id = None

    # 1. Upsert the Collection row (one per user+media)
    coll_stmt = pg_insert(Collection).values(user_id=user_id, media_id=media_id)
    coll_stmt = coll_stmt.on_conflict_do_nothing(constraint="uq_collection_user_media")
    await db.execute(coll_stmt)
    await db.flush()

    # Fetch the canonical collection id
    coll_result = await db.execute(
        select(Collection.id).where(Collection.user_id == user_id, Collection.media_id == media_id)
    )
    collection_id = coll_result.scalar_one()

    # 2. Upsert the CollectionFile row (one per collection+source+source_id)
    file_existed = (await db.execute(
        select(CollectionFile.id).where(
            CollectionFile.collection_id == collection_id,
            CollectionFile.source == source,
            CollectionFile.source_id == source_id,
        )
    )).scalar_one_or_none() is not None
    update_dict: dict = {}
    if connection_id is not None:          update_dict["connection_id"]       = connection_id
    if quality.get("resolution"):         update_dict["resolution"]         = quality["resolution"]
    if quality.get("video_codec"):        update_dict["video_codec"]        = quality["video_codec"]
    if quality.get("audio_codec"):        update_dict["audio_codec"]        = quality["audio_codec"]
    if quality.get("audio_channels"):     update_dict["audio_channels"]     = quality["audio_channels"]
    if quality.get("audio_languages"):    update_dict["audio_languages"]    = quality["audio_languages"]
    if quality.get("subtitle_languages"): update_dict["subtitle_languages"] = quality["subtitle_languages"]
    if quality.get("file_path"):          update_dict["file_path"]          = quality["file_path"]

    file_stmt = pg_insert(CollectionFile).values(
        collection_id=collection_id,
        source=source,
        source_id=source_id,
        connection_id=connection_id,
        resolution=quality.get("resolution"),
        video_codec=quality.get("video_codec"),
        audio_codec=quality.get("audio_codec"),
        audio_channels=quality.get("audio_channels"),
        audio_languages=quality.get("audio_languages", []),
        subtitle_languages=quality.get("subtitle_languages", []),
        file_path=quality.get("file_path"),
    )
    if update_dict:
        file_stmt = file_stmt.on_conflict_do_update(
            constraint="uq_collection_file_source",
            set_=update_dict,
        )
    else:
        file_stmt = file_stmt.on_conflict_do_nothing(constraint="uq_collection_file_source")

    await db.execute(file_stmt)
    await db.flush()
    return not file_existed


async def _push_watched_for_new_item(
    db: AsyncSession,
    user_id: int,
    conn: MediaServerConnection | None,
    source_id: str,
    media_list: list[Media],
) -> bool:
    """A title just landed in ``conn``'s library (library.new / ItemAdded) that
    Scrob already has finished watches of - marked watched before it was
    collected (#420) - so mark it watched on that server too, instead of
    leaving it unwatched until a full push. The server-side counterpart of the
    same fix in the pull sync (see core.server_sync._push_watched_back_to_source).

    Gated on the connection's own push_watched flag. A multi-episode file
    only qualifies when every episode in it is watched, since the server call
    marks the whole file. Checks the server's own state first - marking an
    already-watched item again mints a fresh dated play (#302). Jellyfin/Emby
    get the original watch date; Plex can't be backdated.
    """
    if not conn or not conn.push_watched or conn.type not in ("plex", "jellyfin", "emby") or not media_list:
        return False

    from models.tracking import StreamBaseline
    baseline = await db.get(StreamBaseline, conn.id)
    if baseline is None or not baseline.approved:
        return False


    media_ids = [m.id for m in media_list]
    watched_at_by_media = await db_queries.latest_watched_at(db, user_id, media_ids)
    if len(watched_at_by_media) != len(set(media_ids)):
        return False

    if conn.type == "plex":
        import core.plex as plex_client
        item = await plex_client.get_item(conn.url, conn.token, source_id)
        if item is None or int(item.get("viewCount") or 0) > 0:
            return False
        return await outbound_sync.push_plex_watched_and_record(conn, source_id, user_id, media_ids[0])

    from core import emby as emby_client
    from core import jellyfin as jellyfin_client
    client = emby_client if conn.type == "emby" else jellyfin_client
    item = await client.get_item(conn.url, conn.token, source_id, user_id=conn.server_user_id)
    if item is None or (item.get("UserData") or {}).get("Played"):
        return False
    dates = [d for d in watched_at_by_media.values() if d is not None]
    # Registered before the call so the server's echo can't beat it (#247/#251).
    for media_id in media_ids:
        watch_echo.mark_pushed_watched(user_id, media_id)
    return await client.mark_watched(
        conn.url, conn.token, conn.server_user_id, source_id,
        played_at=max(dates) if dates else None,
    )


async def _remove_collection_entry(
    db: AsyncSession,
    user_id: int,
    media_id: int,
    source: CollectionSource,
    source_id: str,
) -> None:
    """Removes the CollectionFile for this (source, source_id), and the parent
    Collection too if that was the last file backing it (an item can be
    collected from more than one source, e.g. both Plex and Jellyfin Ã¢â‚¬â€ only
    delisting it everywhere should remove it from the user's collection)."""
    from sqlalchemy import delete as sa_delete

    coll_result = await db.execute(
        select(Collection.id).where(Collection.user_id == user_id, Collection.media_id == media_id)
    )
    collection_id = coll_result.scalar_one_or_none()
    if collection_id is None:
        return

    await db.execute(
        sa_delete(CollectionFile).where(
            CollectionFile.collection_id == collection_id,
            CollectionFile.source == source,
            CollectionFile.source_id == source_id,
        )
    )
    await db.flush()

    remaining = await db.execute(
        select(CollectionFile.id).where(CollectionFile.collection_id == collection_id)
    )
    if remaining.first() is None:
        await db.execute(sa_delete(Collection).where(Collection.id == collection_id))
        await db.flush()


async def _backfill_plex_runtime(
    db: AsyncSession, media: Media, data: dict, conn: MediaServerConnection | None, tmdb_key: str | None,
) -> None:
    """Actively fills in Media.runtime when a Plex webhook event finds it
    still missing - without it, the Now Playing bar's live progress
    interpolation can never engage and stays frozen at a flat 0%/whatever
    percent the last event reported (#169). Some Plex clients (e.g. TV apps)
    under-report duration on their first play/resume event, so the current
    event's own duration_ms isn't always enough; asks Plex directly for the
    item next, then TMDB as a last resort. All three sources are best-effort -
    leaves media.runtime untouched (still None) if none of them pan out, to
    be retried on the next event for this item.
    """
    if media.runtime:
        return

    # Each source below is independently wrapped - a webhook-only setup may
    # have no Plex *connection* at all (conn is None, or one exists but its
    # url/token weren't filled in), and a multi-server user's webhook can
    # arrive from a Plex server other than the one configured here, so a
    # "wrong server" lookup failure is a normal, expected outcome, not a bug.
    # One source failing must still let the next be tried, and none of them
    # may ever take the webhook down with it.
    duration_ms = data.get("duration_ms")

    if not duration_ms and conn and getattr(conn, "url", None) and getattr(conn, "token", None) and data.get("plex_rating_key"):
        try:
            import core.plex as plex_client
            item = await plex_client.get_item(conn.url, conn.token, str(data["plex_rating_key"]))
            if item:
                duration_ms = item.get("duration")
        except Exception as e:
            print(f"  Could not fetch Plex item to backfill runtime: {e}")

    if duration_ms:
        try:
            media.runtime = max(1, round(duration_ms / 60000))
            return
        except (TypeError, ValueError) as e:
            print(f"  Could not compute runtime from duration_ms={duration_ms!r}: {e}")

    from_tmdb = await _runtime_from_tmdb(db, media, tmdb_key)
    if from_tmdb:
        media.runtime = from_tmdb


async def _runtime_from_tmdb(db: AsyncSession, media: Media, tmdb_key: str | None) -> int | None:
    """Runtime in minutes from TMDB for a movie or episode, or None. Shared
    last-resort source for the Plex and Jellyfin/Emby runtime backfills -
    best-effort, never raises."""
    if not tmdb_key:
        return None
    try:
        if media.media_type == MediaType.movie and media.tmdb_id:
            data = await tmdb.get_movie(media.tmdb_id, api_key=tmdb_key)
            return data.get("runtime") or None
        if (
            media.media_type == MediaType.episode
            and media.show_id
            and media.season_number is not None
            and media.episode_number is not None
        ):
            show = (await db.execute(select(Show).where(Show.id == media.show_id))).scalar_one_or_none()
            if show and show.tmdb_id:
                data = await tmdb.get_episode(
                    show.tmdb_id, media.season_number, media.episode_number, api_key=tmdb_key,
                )
                return data.get("runtime") or None
    except Exception as e:
        print(f"  Could not backfill runtime from TMDB for media_id={getattr(media, 'id', None)}: {e}")
    return None


_RUNTIME_BACKFILL_EVENTS = (
    "PlaybackStart", "PlaybackProgress", "PlaybackStop",
    "playback.start", "playback.progress", "playback.stop",
)


async def _backfill_jellyfin_runtimes(
    db: AsyncSession, media_list: list["Media"], data: dict, tmdb_key: str | None,
) -> None:
    """Fill Media.runtime for any row in media_list still missing it, from the
    payload's RunTimeTicks (exact for the file) or, failing that, TMDB - then
    commit. Without it the Now Playing bar's live progress interpolation never
    engages for that item (#383). The Plex path already does this via
    _backfill_plex_runtime; Jellyfin/Emby dropped RunTimeTicks after using it
    for the progress ratio.
    """
    changed = False
    for media in media_list:
        if media.runtime:
            continue
        minutes: int | None = None
        ticks = data.get("runtime_ticks")
        if ticks:
            try:
                # RunTimeTicks is 100-nanosecond units: 6e8 ticks per minute.
                minutes = round(int(ticks) / 600_000_000) or None
            except (TypeError, ValueError):
                minutes = None
        if not minutes:
            minutes = await _runtime_from_tmdb(db, media, tmdb_key)
        if minutes and minutes > 0:
            media.runtime = minutes
            changed = True
    if changed:
        await db.commit()


async def _backfill_kodi_runtime(
    db: AsyncSession, media: Media, data: dict, tmdb_key: str | None,
) -> None:
    """Fill Media.runtime when a Kodi-style webhook event finds it missing,
    from the event's own total length (exact for the file) or, failing that,
    TMDB - then commit. The Plex and Jellyfin/Emby paths already do this
    (_backfill_plex_runtime, _backfill_jellyfin_runtimes); this webhook used
    the length only for the progress ratio and dropped it, so an episode TMDB
    has no runtime for yet (a freshly aired one, typically) left the Now
    Playing bar's live progress frozen at the last reported percentage (#383).
    """
    if media.runtime:
        return
    minutes: int | None = None
    total_seconds = data.get("total_seconds")
    if total_seconds:
        try:
            minutes = round(int(total_seconds) / 60) or None
        except (TypeError, ValueError):
            minutes = None
    if not minutes:
        minutes = await _runtime_from_tmdb(db, media, tmdb_key)
    if minutes and minutes > 0:
        media.runtime = minutes
        await db.commit()


async def _backfill_credits_stingers(db: AsyncSession, media: Media, tmdb_key: str | None) -> None:
    """Actively fills in a movie's mid/post-credits-scene flags (#319) when a
    webhook event finds them missing from tmdb_data - a movie enriched before
    this feature shipped has no has_mid_credits_scene/has_post_credits_scene
    keys yet, so the Now Playing bar's badge would otherwise never show for
    it until a manual "Refresh Metadata". Self-heals once per movie: the
    keys are always written together, so their presence (even both False)
    means this has already run.
    """
    if media.media_type != MediaType.movie or not media.tmdb_id or not tmdb_key:
        return
    tmdb_data = media.tmdb_data or {}
    if "has_mid_credits_scene" in tmdb_data:
        return
    try:
        data = await tmdb.get_movie(media.tmdb_id, api_key=tmdb_key)
        has_mid, has_post = tmdb.extract_credits_stingers(data)
        media.tmdb_data = {**tmdb_data, "has_mid_credits_scene": has_mid, "has_post_credits_scene": has_post}
    except Exception as e:
        print(f"  Could not backfill credits-stinger flags for media_id={getattr(media, 'id', None)}: {e}")


async def _resolve_plex_progress(
    data: dict, conn: MediaServerConnection | None,
) -> tuple[float, int]:
    """Plex's play/resume/stop webhook can fire with viewOffset still at 0 -
    the client hasn't reported its real seek position back to the server yet
    (most visible on resume: the Now Playing bar would start over at 0%
    instead of the position playback actually resumed from). Asking Plex
    directly for the item's own last known viewOffset is authoritative -
    it's the same value that powers Plex's own Continue Watching - so it's a
    reliable fallback when the webhook's momentary value is suspiciously 0.
    """
    if data["progress_percent"] > 0:
        return data["progress_percent"], data["progress_seconds"]
    if conn and getattr(conn, "url", None) and getattr(conn, "token", None) and data.get("plex_rating_key"):
        try:
            import core.plex as plex_client
            item = await plex_client.get_item(conn.url, conn.token, str(data["plex_rating_key"]))
            if item:
                view_offset_ms = item.get("viewOffset", 0) or 0
                duration_ms = item.get("duration", 0) or 0
                if duration_ms and view_offset_ms:
                    return round(view_offset_ms / duration_ms, 4), int(view_offset_ms / 1000)
        except Exception as e:
            print(f"  Could not fetch Plex item to resolve authoritative progress: {e}")
    return data["progress_percent"], data["progress_seconds"]
