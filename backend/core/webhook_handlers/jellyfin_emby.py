# ruff: noqa: F401,F821
"""Jellyfin and Emby webhook handlers."""

from . import _shared

globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

async def find_or_create_media_jellyfin(
    data: dict, db: AsyncSession, api_key: str = None, user_id: int | None = None
) -> Media | None:
    # 1. Match by source item ID via CollectionFile (fastest path post-sync).
    # This function is shared by both Jellyfin and Emby webhooks (they're the
    # same REST API) - matching only CollectionSource.jellyfin meant every
    # Emby-sourced item always missed this fast path and fell through to the
    # slower show/tmdb_id resolution below, even for episodes already synced
    # and correctly linked (contributing to #192).
    # A multi-episode file (see #138) has several CollectionFiles sharing this
    # source_id, one per episode - disambiguate by episode_number whenever the
    # caller knows which one it wants (find_or_create_media_jellyfin_multi sets
    # it per sub-call), so this doesn't just grab an arbitrary sibling episode.
    if data["jellyfin_id"]:
        query = (
            select(Media)
            .join(Collection, Collection.media_id == Media.id)
            .join(CollectionFile, CollectionFile.collection_id == Collection.id)
            .where(CollectionFile.source.in_((CollectionSource.jellyfin, CollectionSource.emby)))
            .where(CollectionFile.source_id == data["jellyfin_id"])
        )
        if user_id is not None:
            query = query.where(Collection.user_id == user_id)

        if data["media_type"] == "episode" and data.get("episode_number") is not None:
            query = query.where(Media.episode_number == data["episode_number"])
        result = await db.execute(query)
        media = result.scalars().first()
        if media:
            # This row may predate the series_name/CollectionSource.emby fixes
            # above (or the show lookup simply failed at creation time) and
            # still be missing show linkage - without this, Now Playing keeps
            # showing the bare episode title forever for that item even after
            # upgrading, since this fast path would otherwise return it as-is
            # on every future webhook too (#192 follow-up).
            if media.media_type == MediaType.episode and media.show_id is None:
                show, series_tmdb_id = await _resolve_show_for_episode(data, db, api_key)
                if show:
                    media.show_id = show.id
                    tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, user_id)
                    await enrich_media(
                        media, api_key=api_key, series_tmdb_id=series_tmdb_id,
                        tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
                    )
            return media

    # Resolve show for episode dedup and enrichment
    show, series_tmdb_id = await _resolve_show_for_episode(data, db, api_key)

    # 2. Match by TMDB ID (handles rapid webhook events before first sync, or items
    #    already added via another source / manually Ã¢â‚¬â€ prevents duplicate media rows)
    if data["tmdb_id"]:
        result = await db.execute(
            select(Media).where(
                Media.tmdb_id == int(data["tmdb_id"]),
                Media.media_type == MediaType(data["media_type"]),
            )
        )
        media = result.scalars().first()
        if media:
            if media.media_type == MediaType.episode and media.show_id is None and show:
                media.show_id = show.id
                tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, user_id)
                await enrich_media(
                    media, api_key=api_key, series_tmdb_id=series_tmdb_id,
                    tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
                )
            return media

    # 2b. Movie matching by title + year if TMDB ID is missing
    if data["media_type"] == "movie" and not data["tmdb_id"]:
        # Try local match first to avoid redundant TMDB search
        local_q = select(Media).where(
            Media.media_type == MediaType.movie,
            Media.title.ilike(data["title"]),
        )
        if data.get("year"):
            local_q = local_q.where(Media.release_date.like(f"{data['year']}%"))

        media = (await db.execute(local_q)).scalars().first()
        if media:
            return media

        # Try TMDB search to find the real ID
        try:
            search_res = await tmdb.search_movies(data["title"], year=data.get("year"), api_key=api_key)
            if search_res.get("results"):
                tmdb_movie = search_res["results"][0]
                data["tmdb_id"] = str(tmdb_movie["id"])
                # Check again with the new TMDB ID
                result = await db.execute(
                    select(Media).where(
                        Media.tmdb_id == tmdb_movie["id"],
                        Media.media_type == MediaType.movie,
                    )
                )
                media = result.scalars().first()
                if media:
                    return media
        except Exception:
            pass

    # 2c. Translate a TVDB-native (season, episode) position to the canonical
    #     TMDB one before the raw-number match below (#162) - Jellyfin's own
    #     SeasonNumber/EpisodeNumber follow whatever metadata provider it's
    #     using (TheTVDB, for most anime libraries), which can diverge
    #     entirely from TMDB's structure for the same show. Matching/creating
    #     directly off the raw numbers would produce a second Media row for
    #     an episode that already has a canonical TMDB-numbered one from
    #     Trakt import or any other TMDB-native tracking path.
    if show and data["media_type"] == "episode" and data["season_number"] is not None and data["episode_number"] is not None:
        _, tvdb_api_key, _ = await enrichment.resolve_tvdb_fallback(db, show, user_id)
        canonical_position = await _resolve_tvdb_episode_to_tmdb_position(
            db, show, data["season_number"], data["episode_number"], api_key, tvdb_api_key,
        )
        if canonical_position:
            data["season_number"], data["episode_number"] = canonical_position

    # 3. Match by (show_id, season_number, episode_number) Ã¢â‚¬â€ catches sync-created rows
    #    when the Jellyfin item's TMDB ID is missing or doesn't match
    if show and data["season_number"] is not None and data["episode_number"] is not None:
        result = await db.execute(
            select(Media).where(
                Media.media_type == MediaType.episode,
                Media.show_id == show.id,
                Media.season_number == data["season_number"],
                Media.episode_number == data["episode_number"],
            )
        )
        media = result.scalars().first()
        if media:
            return media

    # Don't create a row for an episode we can't identify at all Ã¢â‚¬â€ it can never
    # be enriched or matched back to a real episode, and would inflate collection counts.
    if data["media_type"] == "episode" and data["season_number"] is None and data["episode_number"] is None and not data["tmdb_id"]:
        print(f"  Skipping unidentifiable episode '{data['title']}' (no season/episode/tmdb_id)")
        return None

    media, _created = await create_media_safely(
        db,
        int(data["tmdb_id"]) if data["tmdb_id"] else None,
        MediaType(data["media_type"]),
        title=data["title"],
        season_number=data["season_number"],
        episode_number=data["episode_number"],
        show_id=show.id if show else None,
    )
    if show and series_tmdb_id:
        tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, user_id)
        media = await enrich_media_safely(
            db, media, api_key=api_key, series_tmdb_id=series_tmdb_id,
            tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
        )
    else:
        await enrich_media(media, api_key=api_key)
    return media


async def find_or_create_media_jellyfin_multi(
    data: dict, db: AsyncSession, api_key: str = None, user_id: int | None = None
) -> list[Media]:
    """Resolves every episode a Jellyfin/Emby webhook event covers - almost
    always just one, but a multi-episode file (IndexNumber..IndexNumberEnd,
    see #138) fires a single webhook event for the whole combined file.
    Expands into one find_or_create_media_jellyfin() call per episode number
    in the span so scrobbling/marking-watched applies to every episode, not
    just the first (the gap bittom reported in #138)."""
    start = data.get("episode_number")
    end = data.get("episode_number_end")
    if data["media_type"] != "episode" or start is None or end is None or end <= start:
        media = await find_or_create_media_jellyfin(data, db, api_key=api_key, user_id=user_id)
        return [media] if media else []

    results: list[Media] = []
    for ep in range(start, end + 1):
        media = await find_or_create_media_jellyfin(dict(data, episode_number=ep), db, api_key=api_key, user_id=user_id)
        if media:
            results.append(media)
    return results


async def _handle_jellyfin_webhook(request: Request, db: AsyncSession, api_key: str, connection_id: int | None = None):
    user_result = await db.execute(select(User).where(User.api_key == api_key))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key")

    body = await request.body()
    if not body:
        return {"status": "ignored", "reason": "empty body"}

    try:
        payload = await request.json()
    except Exception:
        return {"status": "ignored", "reason": "invalid JSON"}

    data = webhook_payloads.parse_jellyfin_payload(payload)
    if not data:
        return {"status": "ignored"}

    notification_type = data["notification_type"]

    if connection_id is not None:
        conn = await _get_connection_by_id(db, user.id, connection_id)
        if conn is None or conn.type != "jellyfin":
            raise HTTPException(status_code=404, detail="Connection not found")
    else:
        conn = await _get_oldest_connection(db, user.id, "jellyfin")

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))
    settings = settings_result.scalar_one_or_none()
    window_minutes = dedup_window_from_settings(settings)
    tmdb_key = await settings_store.get_effective_tmdb_key(db, settings)

    # Almost always one episode; a combined multi-episode file (see #138)
    # resolves to several. "Now playing"/live progress scrobbles below stay
    # keyed on media (the first episode) Ã¢â‚¬â€ a single stream position doesn't
    # map onto per-sub-episode progress. Collection and completed-watch
    # events loop media_list so every episode in the file is covered.
    media_list = await find_or_create_media_jellyfin_multi(data, db, api_key=tmdb_key, user_id=user.id)

    if not media_list:
        return {"status": "ignored", "reason": "episode could not be identified (no season/episode/tmdb_id)"}

    if notification_type in _RUNTIME_BACKFILL_EVENTS:
        await _backfill_jellyfin_runtimes(db, media_list, data, tmdb_key)

    # ItemAdded fires once, right when a title lands in the library Ã¢â‚¬â€ often
    # long before anyone plays it, so "add to collection" can't wait on a
    # playback event to piggy-back on (see #129: an added-but-unwatched item
    # never showed up in Scrob until it was played or a full sync ran).
    if False and notification_type in ("PlaybackStart", "PlaybackProgress", "PlaybackStop", "MarkPlayed", "ItemAdded", "playback.start", "playback.progress", "playback.stop", "item.markplayed"):
        if not conn or conn.sync_collection:
            allow_collection = True
            jellyfin_id = data.get("jellyfin_id")
            if jellyfin_id and conn:
                sel_result = await db.execute(
                    select(JellyfinLibrarySelection).where(JellyfinLibrarySelection.connection_id == conn.id)
                )
                selected_ids = {row.library_id for row in sel_result.scalars().all()}
                if selected_ids:
                    import core.jellyfin as jellyfin_client
                    # user_id is required here - Jellyfin's admin-only Items/{id}
                    # endpoint (no Users/ prefix) throws server-side for a
                    # non-admin token (see #179).
                    item_data = await jellyfin_client.get_item(conn.url, conn.token, jellyfin_id, user_id=conn.server_user_id)
                    library_id: str | None = None
                    if item_data:
                        if item_data.get("Type") == "Episode":
                            series_id = item_data.get("SeriesId")
                            if series_id:
                                series_data = await jellyfin_client.get_item(conn.url, conn.token, series_id, user_id=conn.server_user_id)
                                library_id = (series_data or {}).get("ParentId")
                        else:
                            library_id = item_data.get("ParentId")
                    allow_collection = library_id in selected_ids if library_id else True

            if allow_collection:
                created_file = False
                for m in media_list:
                    created_file |= await _ensure_collection_entry(
                        db, user.id, m.id, CollectionSource.jellyfin, data["jellyfin_id"], data.get("quality"),
                        connection_id=conn.id if conn else None,
                    )
                # Needed here specifically for ItemAdded: unlike the playback
                # notification types, nothing later in this request commits Ã¢â‚¬â€
                # without this, the insert is silently rolled back when the
                # request's session closes (see #129 followup).
                await db.commit()
                if created_file and notification_type == "ItemAdded":
                    await _push_watched_for_new_item(db, user.id, conn, data["jellyfin_id"], media_list)

    # See #129 Ã¢â‚¬â€ the counterpart to ItemAdded above: a title removed from the
    # Jellyfin library should leave the user's collection too, rather than
    # only being cleaned up on the next full sync.
    elif False and notification_type == "ItemDeleted":
        if (not conn or conn.sync_collection) and data.get("jellyfin_id"):
            for m in media_list:
                await _remove_collection_entry(
                    db, user.id, m.id, CollectionSource.jellyfin, data["jellyfin_id"],
                )
            await db.commit()

    if notification_type in ("PlaybackStart", "playback.start", "PlaybackProgress", "playback.progress"):
        if not conn or conn.sync_playback:
            await _persist_provider_progress(db, user.id, media_list, data["progress_percent"], data["progress_seconds"], window_minutes)
        await db.commit()

    elif notification_type in ("PlaybackStop", "playback.stop"):
        # sync_watched and sync_playback are independent toggles - watched status
        # must sync even when continue-watching tracking is off, and _close_session's
        # pending delete needs committing either way (was only ever reached when
        # sync_playback was on, leaving the closed session uncommitted otherwise).
        progress_percent = data["progress_percent"] or 0.0
        progress_seconds = data["progress_seconds"] or 0
        if data.get("played_to_completion"):
            # Trust this over the computed ratio above - an Emby auto-play
            # transition can zero out position/runtime for the item that just
            # finished before this stop event is built, silently dropping a
            # genuine completion under the 5% floor below otherwise (#206).
            progress_percent = 1.0
        # A partial stop is still a playback update. Respect the connection's
        # playback toggle here just as PlaybackProgress does above, without
        # touching Continue Watching state owned by other providers.
        if (not conn or conn.sync_watched) and progress_percent > 0.05 and (
            not conn or conn.sync_playback or progress_percent >= 0.90
        ):
            for m in media_list:
                await _write_watch_event(db, user.id, m.id, progress_percent, progress_seconds, progress_percent >= 0.90, window_minutes)
        await db.commit()
        for m in media_list:
            await scrobble_delivery.forward(settings, m, "stop", progress_percent, db=db)

    elif notification_type in ("MarkPlayed", "item.markplayed"):
        # Same reasoning as PlaybackStop above: _close_session's pending delete
        # needs committing regardless of sync_watched, not only when it fires.
        # A row _write_watch_event reports back as an echo of Scrob's own
        # mark-watched push is not a real play - forwarding it as a scrobble
        # "stop" anyway used to write a spurious now-dated play to every
        # connected Trakt/MDBList/Simkl/Bingebase (#369).
        if not conn or conn.sync_watched:
            await _write_completed_events_and_filter_echoes(
                db, user.id, media_list, data["progress_seconds"], window_minutes
            )
        await db.commit()

    elif notification_type == "UserDataSaved":
        # Jellyfin's official Webhook plugin has no dedicated "mark played"
        # event Ã¢â‚¬â€ manually toggling watched/unwatched (and rating changes,
        # favorites, imports, and every playback tick) all raise this same
        # UserDataSaved notification. SaveReason is the only way to tell a
        # manual watched-state toggle apart from the rest.
        if data.get("save_reason") == "TogglePlayed" and (not conn or conn.sync_watched):
            played = data.get("played")
            if played:
                        # See the matching comment in the MarkPlayed branch above (#369).
                non_echo_media = await _write_completed_events_and_filter_echoes(
                    db, user.id, media_list, data["progress_seconds"], window_minutes
                )
                await db.commit()
                for m in non_echo_media:
                    await scrobble_delivery.forward(settings, m, "stop", 1.0, db=db)
            elif played is False:
                changed_ids = [
                    m.id for m in media_list
                    if await _handle_unwatch_toggle(db, user.id, m)
                ]
                await db.commit()
                if changed_ids:
                    from core import watch_delivery
                    # exclude_connection_id: this unwatch was itself reported BY this
                    # connection - pushing it right back to the same server is what
                    # causes the infinite webhook loop in #190. Still propagates to
                    # any OTHER connection with push_watched enabled. changed_ids
                    # (rather than every m in media_list) additionally skips the
                    # push entirely when nothing was actually deleted - closing the
                    # multi-connection ping-pong case exclude_connection_id alone
                    # doesn't cover (see _handle_unwatch_toggle's docstring).
                    await watch_delivery.push_watch_state(
                        db, user.id, changed_ids, watched=False,
                        exclude_connection_id=conn.id if conn else None,
                    )

    return {"status": "ok", "event": notification_type, "title": data["title"]}


async def _handle_emby_webhook(request: Request, db: AsyncSession, api_key: str, connection_id: int | None = None):
    user_result = await db.execute(select(User).where(User.api_key == api_key))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key")

    body = await request.body()
    if not body:
        return {"status": "ignored", "reason": "empty body"}

    # The Emby Webhooks plugin's default "Request content type" is
    # multipart/form-data with the JSON payload in a form field named
    # "data", not a raw JSON body (#295) - request.json() throws on that
    # (the body starts with a MIME boundary, not "{"), so every Emby
    # webhook event was silently swallowed by the except below and
    # answered 200 OK having done nothing, not just mark-unwatched.
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        try:
            form = await request.form()
            raw = form.get("data")
            payload = json.loads(raw) if raw else None
        except Exception:
            payload = None
        if payload is None:
            return {"status": "ignored", "reason": "invalid multipart payload"}
    else:
        try:
            payload = await request.json()
        except Exception:
            return {"status": "ignored", "reason": "invalid JSON"}

    data = webhook_payloads.parse_jellyfin_payload(payload)
    if not data:
        return {"status": "ignored"}

    notification_type = data["notification_type"]

    if connection_id is not None:
        conn = await _get_connection_by_id(db, user.id, connection_id)
        if conn is None or conn.type != "emby":
            raise HTTPException(status_code=404, detail="Connection not found")
    else:
        conn = await _get_oldest_connection(db, user.id, "emby")

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))
    settings = settings_result.scalar_one_or_none()
    window_minutes = dedup_window_from_settings(settings)
    tmdb_key = await settings_store.get_effective_tmdb_key(db, settings)

    # See the matching comment in _handle_jellyfin_webhook (#138 follow-up).
    media_list = await find_or_create_media_jellyfin_multi(data, db, api_key=tmdb_key, user_id=user.id)

    if not media_list:
        return {"status": "ignored", "reason": "episode could not be identified (no season/episode/tmdb_id)"}

    if notification_type in _RUNTIME_BACKFILL_EVENTS:
        await _backfill_jellyfin_runtimes(db, media_list, data, tmdb_key)

    # See the matching comment in _handle_jellyfin_webhook (#129). Emby's own
    # plugin reports these as dotted-lowercase names (confirmed live, #295) -
    # "library.new" here is its equivalent of Jellyfin's "ItemAdded", kept
    # alongside the Jellyfin-style names since Emby's Webhooks plugin has used
    # both conventions across versions.
    if False and notification_type in ("PlaybackStart", "PlaybackProgress", "PlaybackStop", "MarkPlayed", "ItemAdded", "playback.start", "playback.progress", "playback.stop", "item.markplayed", "library.new"):
        if not conn or conn.sync_collection:
            allow_collection = True
            emby_item_id = data.get("jellyfin_id")
            if emby_item_id and conn:
                sel_result = await db.execute(
                    select(EmbyLibrarySelection).where(EmbyLibrarySelection.connection_id == conn.id)
                )
                selected_ids = {row.library_id for row in sel_result.scalars().all()}
                if selected_ids:
                    import core.emby as emby_client
                    # user_id is required here - same reasoning as the Jellyfin
                    # branch above (see #179).
                    item_data = await emby_client.get_item(conn.url, conn.token, emby_item_id, user_id=conn.server_user_id)
                    library_id: str | None = None
                    if item_data:
                        if item_data.get("Type") == "Episode":
                            series_id = item_data.get("SeriesId")
                            if series_id:
                                series_data = await emby_client.get_item(conn.url, conn.token, series_id, user_id=conn.server_user_id)
                                library_id = (series_data or {}).get("ParentId")
                        else:
                            library_id = item_data.get("ParentId")
                    allow_collection = library_id in selected_ids if library_id else True

            if allow_collection:
                created_file = False
                for m in media_list:
                    created_file |= await _ensure_collection_entry(
                        db, user.id, m.id, CollectionSource.emby, data["jellyfin_id"], data.get("quality"),
                        connection_id=conn.id if conn else None,
                    )
                # See the matching comment in _handle_jellyfin_webhook (#129).
                await db.commit()
                if created_file and notification_type in ("ItemAdded", "library.new"):
                    await _push_watched_for_new_item(db, user.id, conn, data["jellyfin_id"], media_list)

    # See the matching comment in _handle_jellyfin_webhook (#129). "library.deleted"
    # is Emby's dotted-lowercase equivalent of "ItemDeleted" (confirmed live, #295).
    elif False and notification_type in ("ItemDeleted", "library.deleted"):
        if (not conn or conn.sync_collection) and data.get("jellyfin_id"):
            for m in media_list:
                await _remove_collection_entry(
                    db, user.id, m.id, CollectionSource.emby, data["jellyfin_id"],
                )
            await db.commit()

    if notification_type in ("PlaybackStart", "playback.start", "PlaybackProgress", "playback.progress"):
        if not conn or conn.sync_playback:
            await _persist_provider_progress(db, user.id, media_list, data["progress_percent"], data["progress_seconds"], window_minutes)
        await db.commit()

    elif notification_type in ("PlaybackStop", "playback.stop"):
        # sync_watched and sync_playback are independent toggles - watched status
        # must sync even when continue-watching tracking is off, and _close_session's
        # pending delete needs committing either way (was only ever reached when
        # sync_playback was on, leaving the closed session uncommitted otherwise).
        progress_percent = data["progress_percent"] or 0.0
        progress_seconds = data["progress_seconds"] or 0
        if data.get("played_to_completion"):
            # See the matching comment in _handle_jellyfin_webhook (#206).
            progress_percent = 1.0
        if (not conn or conn.sync_watched) and progress_percent > 0.05:
            for m in media_list:
                await _write_watch_event(db, user.id, m.id, progress_percent, progress_seconds, progress_percent >= 0.90, window_minutes)
        await db.commit()
        for m in media_list:
            await scrobble_delivery.forward(settings, m, "stop", progress_percent, db=db)

    elif notification_type in ("MarkPlayed", "item.markplayed"):
        # Same reasoning as PlaybackStop above: _close_session's pending delete
        # needs committing regardless of sync_watched, not only when it fires.
        # See the matching comment in _handle_jellyfin_webhook's MarkPlayed
        # branch - an echoed row must not scrobble onward either (#369).
        if not conn or conn.sync_watched:
            await _write_completed_events_and_filter_echoes(
                db, user.id, media_list, data["progress_seconds"], window_minutes
            )
        await db.commit()

    elif notification_type in ("MarkUnplayed", "item.markunplayed"):
        # Emby's webhook plugin reports mark-unwatched as its own distinct
        # event (unlike Jellyfin, which raises a generic UserDataSaved for
        # every watched-state/rating/favorite toggle) - see the matching
        # played-is-False branch in _handle_jellyfin_webhook for the same
        # unwatch-toggle + cross-connection push reasoning (#295).
        if not conn or conn.sync_watched:
            changed_ids = [
                m.id for m in media_list
                if await _handle_unwatch_toggle(db, user.id, m)
            ]
            await db.commit()
            if changed_ids:
                from core import watch_delivery
                await watch_delivery.push_watch_state(
                    db, user.id, changed_ids, watched=False,
                    exclude_connection_id=conn.id if conn else None,
                )

    return {"status": "ok", "event": notification_type, "title": data["title"]}


async def _handle_jellyfin_scrobble_webhook(
    request: Request, db: AsyncSession, api_key: str, connection_id: int, source: str
):
    user_result = await db.execute(select(User).where(User.api_key == api_key))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key")

    body = await request.body()
    if not body:
        return {"status": "ignored", "reason": "empty body"}

    # Same multipart/form-data quirk as _handle_emby_webhook (#295) - Emby's
    # webhook plugin can send this shared scrobble endpoint the same way.
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        try:
            form = await request.form()
            raw = form.get("data")
            payload = json.loads(raw) if raw else None
        except Exception:
            payload = None
        if payload is None:
            return {"status": "ignored", "reason": "invalid multipart payload"}
    else:
        try:
            payload = await request.json()
        except Exception:
            return {"status": "ignored", "reason": "invalid JSON"}

    data = webhook_payloads.parse_jellyfin_payload(payload)
    if not data:
        return {"status": "ignored"}

    conn = await _get_scrobble_connection_by_id(db, user.id, connection_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Scrobble connection not found")

    notification_type = data["notification_type"]

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))
    settings = settings_result.scalar_one_or_none()
    window_minutes = dedup_window_from_settings(settings)
    tmdb_key = await settings_store.get_effective_tmdb_key(db, settings)

    # See the matching comment in _handle_jellyfin_webhook (#138 follow-up).
    media_list = await find_or_create_media_jellyfin_multi(data, db, api_key=tmdb_key, user_id=user.id)
    # See _duplicated_by_full_connection's docstring (#312) - guards only the
    # outbound scrobble dispatch below, not local session/watch tracking.
    is_duplicate = await _duplicated_by_full_connection(db, source, user.id, data["session_id"])

    if not media_list:
        return {"status": "ignored", "reason": "episode could not be identified (no season/episode/tmdb_id)"}

    if notification_type in _RUNTIME_BACKFILL_EVENTS:
        await _backfill_jellyfin_runtimes(db, media_list, data, tmdb_key)

    coll_source = CollectionSource.jellyfin if source == "jellyfin" else CollectionSource.emby

    # See the matching comment in _handle_jellyfin_webhook (#129). "library.new"/
    # "library.deleted" are Emby's dotted-lowercase equivalents of Jellyfin's
    # "ItemAdded"/"ItemDeleted" (confirmed live, #295) - this handler is shared
    # by both providers, so both naming conventions need to be matched here.
    if False and notification_type in ("PlaybackStart", "PlaybackProgress", "PlaybackStop", "MarkPlayed", "ItemAdded", "playback.start", "playback.progress", "playback.stop", "item.markplayed", "library.new"):
        if conn.sync_collection:
            for m in media_list:
                await _ensure_collection_entry(
                    db, user.id, m.id, coll_source, data["jellyfin_id"], data.get("quality"),
                    # `conn` here is a ScrobbleConnection - a different table
                    # and id sequence from media_server_connections, which is
                    # what collection_files.connection_id is FK'd to. A
                    # scrobble-only connection has no media-server row to link,
                    # so leave it NULL (#339).
                    connection_id=None,
                )
            # See the matching comment in _handle_jellyfin_webhook (#129).
            await db.commit()

    elif False and notification_type in ("ItemDeleted", "library.deleted"):
        if conn.sync_collection and data.get("jellyfin_id"):
            for m in media_list:
                await _remove_collection_entry(
                    db, user.id, m.id, coll_source, data["jellyfin_id"],
                )
            await db.commit()

    if notification_type in ("PlaybackStart", "playback.start", "PlaybackProgress", "playback.progress"):
        if conn.sync_playback:
            await _persist_provider_progress(db, user.id, media_list, data["progress_percent"], data["progress_seconds"], window_minutes)
        await db.commit()

    elif notification_type in ("PlaybackStop", "playback.stop"):
        # sync_watched and sync_playback are independent toggles - watched status
        # must sync even when continue-watching tracking is off, and _close_session's
        # pending delete needs committing either way (was only ever reached when
        # sync_playback was on, leaving the closed session uncommitted otherwise).
        progress_percent = data["progress_percent"] or 0.0
        progress_seconds = data["progress_seconds"] or 0
        if data.get("played_to_completion"):
            # See the matching comment in _handle_jellyfin_webhook (#206).
            progress_percent = 1.0
        if conn.sync_watched and progress_percent > 0.05:
            for m in media_list:
                await _write_watch_event(db, user.id, m.id, progress_percent, progress_seconds, progress_percent >= 0.90, window_minutes)
        await db.commit()
        if not is_duplicate:
            for m in media_list:
                await scrobble_delivery.forward(settings, m, "stop", progress_percent, db=db)

    elif notification_type in ("MarkPlayed", "item.markplayed"):
        # Same reasoning as PlaybackStop above: _close_session's pending delete
        # needs committing regardless of sync_watched, not only when it fires.
        # See the matching comment in _handle_jellyfin_webhook's MarkPlayed
        # branch - an echoed row must not scrobble onward either (#369).
        non_echo_media = media_list
        if conn.sync_watched:
            non_echo_media = await _write_completed_events_and_filter_echoes(
                db, user.id, media_list, data["progress_seconds"], window_minutes
            )
        await db.commit()

    elif notification_type == "UserDataSaved":
        # Jellyfin's official Webhook plugin has no dedicated "mark played"
        # event - manually toggling watched/unwatched raises this same
        # UserDataSaved notification (see the matching comment in
        # _handle_jellyfin_webhook, #129). Scrobble-only connections never
        # handled this at all, so a manual toggle in Jellyfin/Emby's own UI
        # never propagated for them.
        if data.get("save_reason") == "TogglePlayed" and conn.sync_watched:
            played = data.get("played")
            if played:
                        # See the matching comment in the MarkPlayed branch above (#369).
                non_echo_media = await _write_completed_events_and_filter_echoes(
                    db, user.id, media_list, data["progress_seconds"], window_minutes
                )
                await db.commit()
                if not is_duplicate:
                    for m in non_echo_media:
                        await scrobble_delivery.forward(settings, m, "stop", 1.0, db=db)
            elif played is False:
                changed_ids = [
                    m.id for m in media_list
                    if await _handle_unwatch_toggle(db, user.id, m)
                ]
                await db.commit()
                if changed_ids:
                    from core import watch_delivery
                    # Unlike _handle_jellyfin_webhook, there's no exclude_connection_id
                    # here - a ScrobbleConnection has no url of its own, so it can't be
                    # matched against push-enabled MediaServerConnections to identify
                    # "the server this came from" (see #190). This only becomes a loop
                    # if the user also has a separate full MediaServerConnection with
                    # push_watched enabled pointing at that same physical server.
                    # changed_ids still helps here too: skips the push when this
                    # delivery was a no-op (already unwatched), same reasoning as
                    # _handle_jellyfin_webhook.
                    await watch_delivery.push_watch_state(db, user.id, changed_ids, watched=False)

    return {"status": "ok", "event": notification_type, "title": data["title"]}
