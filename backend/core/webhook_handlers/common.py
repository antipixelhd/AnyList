# ruff: noqa: F401,F821
"""Webhook session and media resolution helpers."""

from . import _shared

globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

async def _get_oldest_connection(db: AsyncSession, user_id: int, conn_type: str) -> MediaServerConnection | None:
    result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.user_id == user_id,
            MediaServerConnection.type == conn_type,
        ).order_by(MediaServerConnection.id.asc()).limit(1)
    )
    return result.scalar_one_or_none()


async def _get_connection_by_id(db: AsyncSession, user_id: int, connection_id: int) -> MediaServerConnection | None:
    result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.id == connection_id,
            MediaServerConnection.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def _get_scrobble_connection_by_id(db: AsyncSession, user_id: int, connection_id: int) -> ScrobbleConnection | None:
    result = await db.execute(
        select(ScrobbleConnection).where(
            ScrobbleConnection.id == connection_id,
            ScrobbleConnection.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def _duplicated_by_full_connection(db: AsyncSession, source: str, user_id: int, raw_session_id: str) -> bool:
    """True when a full <source> media-server connection already has an
    active PlaybackSession for this exact server-assigned session id (#312).

    A scrobble-only connection has no server URL/token of its own, so it
    can't identify "the same physical server" the way exclude_connection_id
    does elsewhere (#190) - but `raw_session_id` comes straight from the
    server's own webhook payload (Jellyfin's session_id / Plex's
    session_key), not something Scrob generates, so an identical value
    arriving via both a full connection's webhook and a scrobble-only
    connection's webhook is the server itself reporting the same playback
    twice, e.g. a user with a full connection to one Jellyfin server and a
    scrobble-only connection accidentally also pointed at that same server.
    Two connections to two different servers never collide here, since each
    server mints its own session ids independently.

    Used to skip the *outbound* scrobble dispatch only - local session
    tracking and watch-event writes are left as they already were (the
    latter already has its own 5-minute completed-watch dedup guard, see
    _write_watch_event).
    """
    full_key = f"{source}:{user_id}:{raw_session_id}"
    result = await db.execute(select(PlaybackSession.id).where(PlaybackSession.session_key == full_key))
    return result.scalar_one_or_none() is not None


# Ã¢â€â‚¬Ã¢â€â‚¬ Shared helpers Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬

# Best-effort guard against a webhook delivery being processed twice in quick
# succession Ã¢â‚¬â€ media servers (and any relay/proxy in front of them) retry
# deliveries that don't get a fast 2xx, and nothing upstream de-duplicates
# those retries for us. This only catches immediate repeats within the same
# process; it's not a substitute for a persistent idempotency key, but it's
# low-risk and stops a retried `media.stop`/`media.scrobble` from re-firing
# the outbound Trakt/Simkl/MDBList scrobble calls.
_recent_webhook_deliveries: dict[str, datetime] = {}
_WEBHOOK_DEDUP_WINDOW = timedelta(seconds=15)


def _is_duplicate_webhook_delivery(dedup_key: str) -> bool:
    now = datetime.utcnow()
    if len(_recent_webhook_deliveries) > 2000:
        cutoff = now - _WEBHOOK_DEDUP_WINDOW
        for key, seen_at in list(_recent_webhook_deliveries.items()):
            if seen_at < cutoff:
                del _recent_webhook_deliveries[key]
    last_seen = _recent_webhook_deliveries.get(dedup_key)
    _recent_webhook_deliveries[dedup_key] = now
    return last_seen is not None and (now - last_seen) < _WEBHOOK_DEDUP_WINDOW


async def _get_or_open_session(
    db: AsyncSession,
    session_key: str,
    source: str,
    user_id: int,
    media_id: int,
) -> PlaybackSession:
    """Tolerates a concurrent open of the same session_key racing with this
    one - two webhook events for a session that doesn't exist yet (Jellyfin/
    Emby's PlaybackStart and its first PlaybackProgress, sent back to back)
    can both SELECT nothing and both try to INSERT. Same recovery as
    create_media_safely: add()+flush() inside a savepoint, then on
    IntegrityError re-select and return the row the winner created, so the
    loser applies its own state/progress update on top instead of 500ing
    (#392)."""
    result = await db.execute(
        select(PlaybackSession).where(PlaybackSession.session_key == session_key)
    )
    session = result.scalar_one_or_none()
    if session:
        return session
    session = PlaybackSession(
        session_key=session_key,
        source=source,
        user_id=user_id,
        media_id=media_id,
        progress_percent=0.0,
        progress_seconds=0,
        started_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    try:
        # add() happens *inside* the savepoint, not before it - see
        # create_media_safely's comment on why that ordering matters.
        async with db.begin_nested():
            db.add(session)
            await db.flush()
    except IntegrityError:
        result = await db.execute(
            select(PlaybackSession).where(PlaybackSession.session_key == session_key)
        )
        existing = result.scalar_one_or_none()
        if not existing:
            raise
        return existing
    return session


async def _close_session(db: AsyncSession, session_key: str) -> Optional[PlaybackSession]:
    result = await db.execute(
        select(PlaybackSession).where(PlaybackSession.session_key == session_key)
    )
    session = result.scalar_one_or_none()
    if session:
        await db.delete(session)
    return session


def _episode_for_progress(
    media_list: list["Media"], progress_percent: float, progress_seconds: int
) -> tuple["Media", float, int]:
    """Picks which episode of a multi-episode file (see #138) to treat as
    'currently playing', dividing the combined file's runtime evenly across
    its N episodes - e.g. episode 1 for the first third, episode 2 for the
    next third, episode 3 for the rest. Returns that episode plus its
    progress re-normalized to that episode's own segment (0..1, seconds) so
    the now-playing bar shows a coherent 0->100% per episode instead of
    jumping straight to ~33%/66% then resetting when the episode changes."""
    n = len(media_list)
    pct = progress_percent or 0.0
    idx = min(n - 1, max(0, int(pct * n)))
    segment_pct = max(0.0, min(1.0, pct * n - idx))
    segment_seconds = int(segment_pct * (progress_seconds / pct) / n) if pct > 0 else 0
    return media_list[idx], segment_pct, segment_seconds


async def _update_playback_progress(
    db: AsyncSession,
    user_id: int,
    media_id: int,
    progress_percent: float,
    progress_seconds: int,
) -> None:
    """Updates persistent in-progress state (Continue Watching)."""
    # Don't track progress below 5% or above 90% (those are handled by scrobble)
    if progress_percent < 0.05 or progress_percent >= 0.90:
        # If we already have progress and it's now outside the range, delete it
        await db.execute(
            delete(PlaybackProgress).where(
                PlaybackProgress.user_id == user_id,
                PlaybackProgress.media_id == media_id
            )
        )
        return

    result = await db.execute(
        select(PlaybackProgress).where(
            PlaybackProgress.user_id == user_id,
            PlaybackProgress.media_id == media_id
        )
    )
    progress = result.scalar_one_or_none()
    if progress:
        progress.progress_percent = progress_percent
        progress.progress_seconds = progress_seconds
        progress.updated_at = datetime.utcnow()
    else:
        db.add(PlaybackProgress(
            user_id=user_id,
            media_id=media_id,
            progress_percent=progress_percent,
            progress_seconds=progress_seconds,
            updated_at=datetime.utcnow(),
        ))


async def _persist_provider_progress(
    db: AsyncSession, user_id: int, media_list: list["Media"],
    progress_percent: float, progress_seconds: int,
    window_minutes: int = DEFAULT_DEDUP_WINDOW_MINUTES,
) -> None:
    """Persist provider progress without creating a live playback session."""
    if progress_percent <= 0 or progress_seconds <= 0:
        return
    current, segment_percent, segment_seconds = _episode_for_progress(media_list, progress_percent, progress_seconds)
    await _update_playback_progress(db, user_id, current.id, segment_percent, segment_seconds)


async def _write_watch_event(
    db: AsyncSession,
    user_id: int,
    media_id: int,
    progress_percent: float,
    progress_seconds: int,
    completed: bool,
    window_minutes: int = DEFAULT_DEDUP_WINDOW_MINUTES,
) -> bool:
    """Returns False only when this call was consumed as a push-watched echo
    (see the _recently_pushed_watched comment above) - True in every other
    case, including the "already have a recent one" duplicate branch below
    and the plain progress-update branch, since both are real, non-echo
    events. A caller looping over multiple media in one webhook (a
    multi-episode file) uses this to also skip forwarding an echoed row on as
    a scrobble "stop" - an echo is not a play, nothing should leave the
    building for it (#369)."""
    if completed:
        # Echo of a mark-watched call Scrob itself just pushed to this server
        # (see the _recently_pushed_watched comment above) - not a real play.
        if watch_echo.consume_recently_pushed_watched(user_id, media_id):
            return False

        # A single completed viewing is often reported by more than one webhook
        # event for the same session (e.g. Plex sends both `media.scrobble` at
        # ~90% and `media.stop` when the session actually closes) Ã¢â‚¬â€ without this
        # guard each one adds its own WatchEvent row. Also catches the same play
        # arriving again from a different source within the user's configured
        # window (#390), since find_duplicate_watch_event doesn't care which
        # source either row came from.
        now = datetime.utcnow()
        if await find_duplicate_watch_event(db, user_id, media_id, now, window_minutes) is not None:
            return True
        event = WatchEvent(
            user_id=user_id,
            media_id=media_id,
            watched_at=now,
            progress_seconds=progress_seconds,
            progress_percent=1.0,
            completed=True,
            play_count=1,
            # watched_at is this server's receipt time, not the media server's own
            # record of the play Ã¢â‚¬â€ provisional until an authoritative sync (e.g.
            # Plex's history backfill) confirms/corrects it. See GitHub #135.
            provisional=True,
        )
        db.add(event)
        # Remove any in-progress marker since it's now done
        await db.execute(
            delete(PlaybackProgress).where(
                PlaybackProgress.user_id == user_id,
                PlaybackProgress.media_id == media_id
            )
        )
        await db.flush()
        await record_rewatch_progress(db, user_id, media_id, event.id)
        return True
    else:
        # Just update in-progress state, don't add to WatchEvent (History)
        await _update_playback_progress(db, user_id, media_id, progress_percent, progress_seconds)
        return True


async def _write_completed_events_and_filter_echoes(
    db: AsyncSession, user_id: int, media_list: list["Media"], progress_seconds: int,
    window_minutes: int = DEFAULT_DEDUP_WINDOW_MINUTES,
) -> list["Media"]:
    """Writes a completed WatchEvent for each item in media_list (a Jellyfin/
    Emby "mark played" webhook can carry more than one for a multi-episode
    file), returning only the ones that weren't push-watched echoes - see
    _write_watch_event's docstring. Every mark-played/TogglePlayed handler
    below scrobbles "stop" onward for whatever this returns, not for
    media_list itself, so an echoed row - not a real play - never reaches
    Trakt/MDBList/Simkl/Bingebase either (#369)."""
    return [
        m for m in media_list
        if await _write_watch_event(db, user_id, m.id, 1.0, progress_seconds, True, window_minutes)
    ]


async def _handle_unwatch_toggle(db: AsyncSession, user_id: int, media: Media) -> bool:
    """Server-reported "mark unwatched" for one item - Jellyfin's webhook
    plugin reports this via UserDataSaved/TogglePlayed, Emby's via its own
    MarkUnplayed event (see the handling for each below). While a rewatch is
    active for the media's show, this only undoes
    that episode's progress on the current cycle - real watch history is left
    untouched either way. Without an active rewatch, it removes all watch
    history for the item, matching this connection's normal bidirectional
    watched-status sync.

    Returns whether any row was actually deleted - callers use this to skip
    re-pushing the "unwatched" state out when this was a no-op (already
    unwatched). Without it, two two-way-sync connections can ping-pong: A's
    webhook pushes unwatched to B (excluding A), B's own webhook fires back
    reporting the same already-applied unwatch, and - since that inbound
    connection is B, not A - a naive re-push would go back out to A too,
    forever (see #190).
    """
    active_rewatch = None
    if media.media_type == MediaType.episode and media.show_id:
        active_rewatch = await get_active_rewatch(db, user_id, media.show_id)
    if active_rewatch:
        result = await db.execute(
            delete(RewatchProgress).where(
                RewatchProgress.rewatch_id == active_rewatch.id,
                RewatchProgress.media_id == media.id,
            )
        )
    else:
        result = await db.execute(
            delete(WatchEvent).where(
                WatchEvent.user_id == user_id,
                WatchEvent.media_id == media.id,
            )
        )
    return bool(result.rowcount)


# Ã¢â€â‚¬Ã¢â€â‚¬ Jellyfin Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬


async def _resolve_tvdb_episode_to_tmdb_position(
    db: AsyncSession, show: Show, season_number: int, episode_number: int,
    tmdb_api_key: str | None, tvdb_api_key: str | None,
) -> tuple[int, int] | None:
    """(tmdb_season_number, tmdb_episode_number) for a TVDB-native (season,
    episode) position reported by a Jellyfin/Emby webhook (#162).

    Jellyfin's own SeasonNumber/EpisodeNumber are whatever its metadata
    provider assigns (TheTVDB, for most anime libraries), not necessarily
    TMDB's numbering - for a show where the two disagree, matching/creating
    a Media row directly off these raw numbers produces a second, divergent
    row for an episode that already has a canonical TMDB-numbered one (from
    Trakt import, or any other TMDB-native tracking path).

    Checks the existing mapping first (the common case, a cheap indexed
    lookup); only falls back to computing it on demand (one extra TMDB+TVDB
    season fetch, cached in EpisodeOrderMapping from then on) the first time
    this show/season combination is seen. Returns None - the caller falls
    through to the existing raw-number behavior unchanged - if there's no
    TVDB id, no TVDB key configured, or the position genuinely doesn't exist
    on TMDB's side (real TVDB-only content, #101).

    Never raises - same contract as enrichment.resolve_tvdb_fallback: an enrichment/
    identity nicety failing must not fail the webhook.
    """
    if not (show.tvdb_id and tmdb_api_key and tvdb_api_key):
        return None
    try:
        mapping = await get_mapping_by_tvdb_position(db, show.tmdb_id, season_number, episode_number)
        if mapping:
            return mapping.tmdb_season_number, mapping.tmdb_episode_number

        new_mappings = await ensure_episode_order_mapping_for_season(
            db, show, season_number, tmdb_api_key, tvdb_api_key
        )
        if not new_mappings:
            return None

        # A show's next scrobble after this resolves the mapping is exactly
        # when a previously-mistracked episode (recorded under the old raw-
        # number behavior, before this show's mapping was ever computed) can
        # finally be detected and merged - not just future episodes going
        # forward from here.
        try:
            await reconcile_divergent_episode_media(db, show, season_number=season_number)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Reconciliation failed for show=%s season=%s", show.id, season_number
            )

        match = next(
            (m for m in new_mappings if m.tvdb_season_number == season_number and m.tvdb_episode_number == episode_number),
            None,
        )
        return (match.tmdb_season_number, match.tmdb_episode_number) if match else None
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "TVDB episode position resolution failed for show=%s season=%s episode=%s",
            show.id, season_number, episode_number,
        )
        return None


async def _translate_plex_tvdb_episode_position(
    data: dict, db: AsyncSession, series_tmdb_id: int | None,
    user_id: int | None, tmdb_api_key: str | None,
) -> None:
    """#335: when the user has explicitly put this show on TVDB (aired) episode
    order, Plex reports its TVDB-native (season, episode) numbers. Rewrite them
    in-place to the canonical TMDB position before find_or_create_media_plex's
    raw-number match/create, the same translation find_or_create_media_jellyfin
    does for #162.

    Unlike the Jellyfin path this is gated on the explicit per-show order
    preference: Plex defaults to TMDB numbering, so a show still on the default
    must never be touched. No-op (and never raises) if anything needed is
    missing or the position genuinely doesn't exist on TMDB's side.
    """
    if not (
        user_id
        and series_tmdb_id
        and data.get("media_type") == "episode"
        and not data.get("tmdb_id")
        and data.get("season_number") is not None
        and data.get("episode_number") is not None
    ):
        return
    try:
        order_pref = await get_episode_order(db, user_id, series_tmdb_id)
        if not order_pref or order_pref.episode_order != "tvdb":
            return
        show_row = (
            await db.execute(select(Show).where(Show.tmdb_id == series_tmdb_id))
        ).scalar_one_or_none()
        if not show_row or not show_row.tvdb_id:
            return
        _, tvdb_api_key, _ = await enrichment.resolve_tvdb_fallback(db, show_row, user_id)
        canonical = await _resolve_tvdb_episode_to_tmdb_position(
            db, show_row, data["season_number"], data["episode_number"],
            tmdb_api_key, tvdb_api_key,
        )
        if canonical:
            data["season_number"], data["episode_number"] = canonical
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Plex TVDB episode position translation failed (series_tmdb_id=%s s=%s e=%s)",
            series_tmdb_id, data.get("season_number"), data.get("episode_number"),
        )


def _parse_year(value) -> int | None:
    """A four-digit year from an int, a bare "2016", or a "2016-05-13" date."""
    if value is None:
        return None
    text = str(value)[:4]
    return int(text) if text.isdigit() and len(text) == 4 else None


def _pick_show_by_year(shows: list[Show], year: int | None) -> Show | None:
    """From same-title candidates, the one whose first_air_date year is within
    a year of `year`. Falls back to the first candidate when there's nothing
    to match on or nothing lines up - a guess is still better than None, and
    it's what the code did before the year check existed (#373)."""
    shows = list(shows)
    if not shows or len(shows) == 1 or year is None:
        return shows[0] if shows else None
    for show in shows:
        show_year = _parse_year(show.first_air_date)
        if show_year is not None and abs(show_year - year) <= 1:
            return show
    return shows[0]


async def _resolve_show_for_episode(
    data: dict, db: AsyncSession, api_key: str = None
) -> tuple[Show | None, int | None]:
    """(show, series_tmdb_id) for a parsed Jellyfin/Emby webhook payload.
    Falls back to a series_name lookup (local Show table, then TMDB search)
    when the payload carries no series_tmdb_id - the flat plugin format never
    has one, and Emby's nested webhooks omit it too (#192). When two shows
    share a title, the payload's series_year picks between them (#373)."""
    show = None
    series_tmdb_id = int(data["series_tmdb_id"]) if data.get("series_tmdb_id") else None

    if data["media_type"] == "episode" and not series_tmdb_id and data.get("series_name"):
        # Flat format: no series_tmdb_id Ã¢â‚¬â€ try local Show table first, then TMDB search
        series_year = _parse_year(data.get("series_year"))
        local_result = await db.execute(
            select(Show).where(Show.title.ilike(data["series_name"]))
        )
        local_show = _pick_show_by_year(local_result.scalars().all(), series_year)
        if local_show:
            series_tmdb_id = local_show.tmdb_id
        else:
            try:
                res = None
                if series_year:
                    res = await tmdb.search_shows(data["series_name"], year=series_year, api_key=api_key)
                if not res or not res.get("results"):
                    res = await tmdb.search_shows(data["series_name"], api_key=api_key)
                if res.get("results"):
                    series_tmdb_id = res["results"][0]["id"]
            except Exception:
                pass

    if data["media_type"] == "episode" and series_tmdb_id:
        try:
            show = await show_metadata.find_or_create_show(db, series_tmdb_id, api_key)
        except Exception:
            pass

    return show, series_tmdb_id
