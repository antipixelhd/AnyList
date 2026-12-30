# ruff: noqa: F401,F821
"""Plex webhook handlers."""

from . import _shared

globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

async def find_or_create_media_plex(
    data: dict, db: AsyncSession, api_key: str = None, conn: MediaServerConnection | None = None,
    user_id: int | None = None,
) -> Media | None:
    # Fastest path: match via CollectionFile source_id (plex ratingKey).
    # This works even after season remaps where show_id/season_number no longer
    # match what Plex reports in the webhook payload.
    if data.get("plex_rating_key"):
        cf_result = await db.execute(
            select(Media)
            .join(Collection, Collection.media_id == Media.id)
            .join(CollectionFile, CollectionFile.collection_id == Collection.id)
            .where(
                CollectionFile.source == CollectionSource.plex,
                CollectionFile.source_id == data["plex_rating_key"],
                *(([Collection.user_id == user_id] if user_id is not None else [])),
                *(([CollectionFile.connection_id == conn.id] if conn is not None else [])),
            )
        )
        media = cf_result.scalars().first()
        if media:
            return media

    series_tmdb_id: Optional[int] = int(data["grandparent_tmdb_id"]) if data.get("grandparent_tmdb_id") else None

    # If missing series_tmdb_id, try to resolve it via other identifiers
    if data["media_type"] == "episode" and not series_tmdb_id:
        # 1. Try grandparent TVDB/IMDb
        if data.get("grandparent_tvdb_id"):
            try:
                res = await tmdb.find_by_external_id(data["grandparent_tvdb_id"], "tvdb_id", api_key=api_key)
                if res.get("tv_results"):
                    series_tmdb_id = res["tv_results"][0]["id"]
            except Exception: pass

        if not series_tmdb_id and data.get("grandparent_imdb_id"):
            try:
                res = await tmdb.find_by_external_id(data["grandparent_imdb_id"], "imdb_id", api_key=api_key)
                if res.get("tv_results"):
                    series_tmdb_id = res["tv_results"][0]["id"]
            except Exception: pass

        # 2. Try episode identifiers (TMDB Find returns show context)
        if not series_tmdb_id and data.get("tvdb_id"):
            try:
                res = await tmdb.find_by_external_id(data["tvdb_id"], "tvdb_id", api_key=api_key)
                if res.get("tv_episode_results"):
                    series_tmdb_id = res["tv_episode_results"][0].get("show_id")
            except Exception: pass

        if not series_tmdb_id and data.get("imdb_id"):
            try:
                res = await tmdb.find_by_external_id(data["imdb_id"], "imdb_id", api_key=api_key)
                if res.get("tv_episode_results"):
                    series_tmdb_id = res["tv_episode_results"][0].get("show_id")
            except Exception: pass

        # 3. Fetch grandparent show from Plex to extract its TMDB GUID
        #    (needed when grandparentGuid is a plex://show/xxx internal ID)
        if not series_tmdb_id and data.get("grandparent_rating_key") and conn:
            try:
                import core.plex as plex_client
                show_item = await plex_client.get_item(conn.url, conn.token, data["grandparent_rating_key"])
                if show_item:
                    # get_guids() falls back to the lowercase 'guid' string a
                    # legacy-agent show has instead of a Guid array, and
                    # extract_tmdb_id/extract_tvdb_id understand the HAMA
                    # agent's packed scheme too, so an older/manually-matched
                    # or HAMA-scanned show can still resolve here.
                    show_guids = plex_client.get_guids(show_item)
                    series_tmdb_id = plex_client.extract_tmdb_id(show_guids)
                    # Also try TVDB on the show if TMDB still not found
                    if not series_tmdb_id:
                        show_tvdb_id = plex_client.extract_tvdb_id(show_guids)
                        if show_tvdb_id:
                            try:
                                res = await tmdb.find_by_external_id(show_tvdb_id, "tvdb_id", api_key=api_key)
                                if res.get("tv_results"):
                                    series_tmdb_id = res["tv_results"][0]["id"]
                            except Exception:
                                pass
            except Exception:
                pass

        # 4. Last resort: search by show title Ã¢â‚¬â€ exact name match only to avoid false positives
        #    (a fuzzy first-result on a show that doesn't exist on TMDB at all causes wrong linkage).
        if not series_tmdb_id and data.get("grandparent_title"):
            try:
                res = await tmdb.search_shows(data["grandparent_title"], api_key=api_key)
                gt_lower = data["grandparent_title"].lower()
                for r in (res.get("results") or [])[:3]:
                    if r.get("name", "").lower() == gt_lower or r.get("original_name", "").lower() == gt_lower:
                        series_tmdb_id = r["id"]
                        break
            except Exception: pass

    # When we couldn't verify the parent show on TMDB via any identifier, discard any
    # episode-level TMDB ID that Plex provided. Plex sometimes assigns a movie's TMDB ID
    # to episodes it can't match (the show exists only on TVDB/IMDB, not TMDB).
    if data["media_type"] == "episode" and not series_tmdb_id:
        data["tmdb_id"] = None

    if data["tmdb_id"]:
        tmdb_id_int = int(data["tmdb_id"])
        media_type = MediaType(data["media_type"])
        result = await db.execute(
            select(Media).where(
                Media.tmdb_id == tmdb_id_int,
                Media.media_type == media_type,
            )
        )
        media = result.scalars().first()
        if media:
            show: Show | None = None
            if media.media_type == MediaType.episode and media.show_id is None and series_tmdb_id:
                # Backfill show context if this episode record was created without it
                try:
                    show = await show_metadata.find_or_create_show(db, series_tmdb_id, api_key)
                    media.show_id = show.id
                except Exception as e:
                    print(f"  Could not backfill show context for episode: {e}")
            elif media.media_type == MediaType.episode and media.show_id is not None:
                show_result = await db.execute(select(Show).where(Show.id == media.show_id))
                show = show_result.scalar_one_or_none()

            if media.media_type == MediaType.episode and show:
                # Refresh title/metadata from TMDB on every match, not just
                # once at creation - Plex's own title for a brand-new episode
                # can still be a pre-air working title (#394: "TTT Anniversary"
                # vs. the aired "125 Years Young"), and unlike the episode/
                # season pages (which always fetch TMDB live), this cached row
                # was otherwise never revisited again after creation.
                # enrich_media already tolerates a TMDB failure internally,
                # leaving the existing row exactly as it was rather than
                # raising or blanking anything out.
                try:
                    tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, user_id)
                    media = await enrich_media_safely(
                        db, media, api_key=api_key, series_tmdb_id=series_tmdb_id or show.tmdb_id,
                        tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
                    )
                except Exception as e:
                    print(f"  Could not refresh episode metadata: {e}")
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

    # Don't create a row for an episode we can't identify at all Ã¢â‚¬â€ it can never
    # be enriched or matched back to a real episode, and would inflate collection counts.
    if data["media_type"] == "episode" and data["season_number"] is None and data["episode_number"] is None and not data["tmdb_id"]:
        print(f"  Skipping unidentifiable episode '{data['title']}' (no season/episode/tmdb_id)")
        return None

    # #335: if the user put this show on TVDB (aired) order, rewrite the
    # TVDB-native (season, episode) Plex reported to the canonical TMDB position
    # before the raw-number match/create below.
    await _translate_plex_tvdb_episode_position(data, db, series_tmdb_id, user_id, api_key)

    # For episodes without a TMDB ID, look up by show+season+episode before creating
    # to avoid duplicate Media rows on repeated webhook events (e.g. episodes not yet
    # on TMDB that Plex tracks only by season/episode number).
    if data["media_type"] == "episode" and not data["tmdb_id"] and series_tmdb_id and data["season_number"] is not None and data["episode_number"] is not None:
        show_result = await db.execute(select(Show).where(Show.tmdb_id == series_tmdb_id))
        existing_show = show_result.scalar_one_or_none()
        if existing_show:
            ep_result = await db.execute(
                select(Media).where(
                    Media.show_id == existing_show.id,
                    Media.season_number == data["season_number"],
                    Media.episode_number == data["episode_number"],
                    Media.media_type == MediaType.episode,
                )
            )
            existing_ep = ep_result.scalars().first()
            if existing_ep:
                return existing_ep

    media, created = await create_media_safely(
        db,
        int(data["tmdb_id"]) if data["tmdb_id"] else None,
        MediaType(data["media_type"]),
        title=data["title"],
        season_number=data["season_number"],
        episode_number=data["episode_number"],
    )
    if created and media.media_type == MediaType.episode and not series_tmdb_id and data.get("grandparent_title"):
        media.tmdb_data = {"show_title": data["grandparent_title"]}

    if media.media_type == MediaType.episode and series_tmdb_id:
        try:
            show = await show_metadata.find_or_create_show(db, series_tmdb_id, api_key)
            media.show_id = show.id
            tvdb_id, tvdb_api_key, tvdb_lang = await enrichment.resolve_tvdb_fallback(db, show, user_id)
            media = await enrich_media_safely(
                db, media, api_key=api_key, series_tmdb_id=series_tmdb_id,
                tvdb_id=tvdb_id, tvdb_api_key=tvdb_api_key, tvdb_lang=tvdb_lang,
            )
        except Exception as e:
            print(f"  Could not enrich episode with show context: {e}")
    else:
        await enrich_media(media, api_key=api_key)
    return media


async def _handle_plex_webhook(request: Request, db: AsyncSession, api_key: str, connection_id: int | None = None):
    user_result = await db.execute(select(User).where(User.api_key == api_key))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key")

    try:
        form = await request.form()
    except Exception as e:
        return {"status": "error", "reason": f"form parse failed: {e}"}

    raw_payload = form.get("payload")
    if not raw_payload:
        return {"status": "ignored", "reason": "no payload field"}

    try:
        payload = json.loads(str(raw_payload))
    except (json.JSONDecodeError, TypeError):
        return {"status": "ignored", "reason": "invalid JSON"}

    event = payload.get("event", "unknown")

    data = webhook_payloads.parse_plex_payload(payload)
    if not data:
        return {"status": "ignored"}

    if connection_id is not None:
        conn = await _get_connection_by_id(db, user.id, connection_id)
        if conn is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        if conn.type != "plex":
            raise HTTPException(status_code=404, detail="Connection not found")
    else:
        conn = await _get_oldest_connection(db, user.id, "plex")

    # If a plex server_username is configured on the connection, enforce it.
    account_title = data.get("account_title", "")
    if account_title and conn and conn.server_username:
        if account_title.lower() != conn.server_username.strip().lower():
            return {"status": "ignored", "reason": f"event for plex user '{account_title}' does not match connection '{conn.server_username}'"}

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))
    settings = settings_result.scalar_one_or_none()
    window_minutes = dedup_window_from_settings(settings)
    tmdb_key = await settings_store.get_effective_tmdb_key(db, settings)

    session_key = f"plex:{user.id}:{data['session_key']}"

    if event in ("media.play", "media.resume", "media.pause", "media.stop", "media.scrobble", "media.rate"):
        if _is_duplicate_webhook_delivery(f"{session_key}:{event}"):
            return {"status": "ignored", "reason": "duplicate webhook delivery"}

    if event in ("media.play", "media.resume", "media.pause", "media.stop", "media.scrobble"):
        media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=conn, user_id=user.id)
        if media is None:
            return {"status": "ignored", "reason": "episode could not be identified (no season/episode/tmdb_id)"}

    if event == "media.play":
        if not conn or conn.sync_playback:
            session = await _get_or_open_session(db, session_key, "plex", user.id, media.id)
            session.state = "playing"
            session.updated_at = datetime.utcnow()
            resolved_percent, resolved_seconds = await _resolve_plex_progress(data, conn)
            if resolved_percent > 0:
                session.progress_percent = resolved_percent
                session.progress_seconds = resolved_seconds
            await _backfill_plex_runtime(db, media, data, conn, tmdb_key)
            await _backfill_credits_stingers(db, media, tmdb_key)
            await db.commit()
        await scrobble_delivery.forward(settings, media, "start", data["progress_percent"], db=db)

    elif event == "media.resume":
        media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=conn, user_id=user.id)
        if media is None:
            return {"status": "ignored", "reason": "episode could not be identified (no season/episode/tmdb_id)"}
        if not conn or conn.sync_playback:
            session = await _get_or_open_session(db, session_key, "plex", user.id, media.id)
            session.state = "playing"
            # Same resolution as media.play above - Plex can fire this before
            # the player has reported its actual seek position, so a 0 here
            # is often stale rather than a real "back to the start" resume.
            resolved_percent, resolved_seconds = await _resolve_plex_progress(data, conn)
            if resolved_percent > 0:
                session.progress_percent = resolved_percent
                session.progress_seconds = resolved_seconds
            session.updated_at = datetime.utcnow()
            await _backfill_plex_runtime(db, media, data, conn, tmdb_key)
            await _backfill_credits_stingers(db, media, tmdb_key)
            await db.commit()
        await scrobble_delivery.forward(settings, media, "start", data["progress_percent"], db=db)

    elif event == "media.pause":
        if not conn or conn.sync_playback:
            result = await db.execute(
                select(PlaybackSession).where(PlaybackSession.session_key == session_key)
            )
            session = result.scalar_one_or_none()
            if session:
                session.state = "paused"
                session.progress_percent = data["progress_percent"]
                session.progress_seconds = data["progress_seconds"]
                session.updated_at = datetime.utcnow()
                await _backfill_plex_runtime(db, media, data, conn, tmdb_key)
                await _backfill_credits_stingers(db, media, tmdb_key)
                await db.commit()
        await scrobble_delivery.forward(settings, media, "pause", data["progress_percent"], db=db)

    elif event == "media.stop":
        session = await _close_session(db, session_key)
        progress_percent, progress_seconds = await _resolve_plex_progress(data, conn)
        if progress_percent <= 0:
            progress_percent = session.progress_percent if session else 0.0
            progress_seconds = session.progress_seconds if session else 0
        if not conn or conn.sync_playback:
            media_id = session.media_id if session else None
            if media_id is None:
                fallback = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=conn, user_id=user.id)
                media_id = fallback.id if fallback else None
            if media_id and (not conn or conn.sync_watched) and progress_percent > 0.05:
                await _write_watch_event(
                    db, user.id, media_id,
                    progress_percent, progress_seconds,
                    progress_percent >= 0.90,
                    window_minutes,
                )
            await _backfill_plex_runtime(db, media, data, conn, tmdb_key)
            await _backfill_credits_stingers(db, media, tmdb_key)
            await db.commit()
        await scrobble_delivery.forward(settings, media, "stop", progress_percent, db=db)

    elif event == "media.scrobble":
        if not conn or conn.sync_watched:
            media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=conn, user_id=user.id)
            if media:
                await _write_watch_event(db, user.id, media.id, 1.0, data["progress_seconds"], True, window_minutes)
            await db.commit()

    elif event == "media.rate":
        if not conn or conn.sync_ratings:
            media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=conn, user_id=user.id)
            rating_value = data.get("rating")

            existing = await db.execute(
                select(Rating).where(Rating.media_id == media.id, Rating.user_id == user.id)
            )
            existing_rating = existing.scalar_one_or_none()

            if rating_value is None or float(rating_value) == 0:
                if existing_rating:
                    await db.delete(existing_rating)
                    await db.commit()
            else:
                if existing_rating:
                    existing_rating.rating = float(rating_value)
                    existing_rating.rated_at = datetime.utcnow()
                else:
                    db.add(Rating(
                        media_id=media.id,
                        user_id=user.id,
                        rating=float(rating_value),
                    ))
                await db.commit()

    elif event == "library.new":
        if not conn or conn.sync_collection:
            section_id = data.get("library_section_id")
            if section_id and conn:
                sel_result = await db.execute(
                    select(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id)
                )
                selected_keys = {row.library_key for row in sel_result.scalars().all()}
                if selected_keys and section_id not in selected_keys:
                    return {"status": "ignored", "reason": f"library section {section_id} not in sync selection"}

            import core.plex as plex_client

            plex_media_type = 1 if data["media_type"] == "movie" else 4
            recent_items: list = []
            if section_id and conn:
                recent_items = await plex_client.get_recently_added(
                    conn.url, conn.token, section_id, plex_media_type
                )

            payload_key = data.get("plex_rating_key")
            recent_keys = {str(it.get("ratingKey")) for it in recent_items}
            if payload_key:
                payload_item = await plex_client.get_item(conn.url, conn.token, payload_key) if conn else None
                if payload_item:
                    # Always prefer the individually-fetched item Ã¢â‚¬â€ bulk recentlyAdded
                    # omits Part.Stream data so audio/subtitle languages would be empty.
                    recent_items = [it for it in recent_items if str(it.get("ratingKey")) != str(payload_key)]
                    recent_items.insert(0, payload_item)
                elif str(payload_key) not in recent_keys:
                    recent_items = []

            new_plex_items: list[tuple[str, Media]] = []
            if recent_items:
                for plex_item in recent_items:
                    item_guids = plex_client.get_guids(plex_item)
                    item_tmdb_id = plex_client.extract_tmdb_id(item_guids)
                    item_rating_key = str(plex_item.get("ratingKey", ""))
                    item_quality = plex_client.extract_quality(plex_item.get("Media", []))

                    item_data = {
                        "media_type": "movie" if plex_item.get("type") == "movie" else "episode",
                        "tmdb_id": str(item_tmdb_id) if item_tmdb_id else None,
                        "tvdb_id": plex_client.extract_tvdb_id(item_guids),
                        "imdb_id": plex_client.extract_imdb_id(item_guids),
                        "title": plex_item.get("title") or plex_item.get("grandparentTitle", ""),
                        "season_number": plex_item.get("parentIndex"),
                        "episode_number": plex_item.get("index"),
                        "plex_rating_key": item_rating_key,
                        "grandparent_rating_key": str(plex_item["grandparentRatingKey"]) if plex_item.get("grandparentRatingKey") else None,
                        "grandparent_title": plex_item.get("grandparentTitle"),
                        "grandparent_tmdb_id": None,
                        "grandparent_tvdb_id": None,
                        "grandparent_imdb_id": None,
                        "quality": item_quality,
                    }
                    # Same extract_* helpers as item_guids above (not raw
                    # regex) so a HAMA-agent show's grandparentGuid resolves
                    # here too - see the matching comment in parse_plex_payload.
                    grandparent_guids = [{"id": plex_item.get("grandparentGuid", "")}]
                    _gp_tmdb_id = plex_client.extract_tmdb_id(grandparent_guids)
                    item_data["grandparent_tmdb_id"] = str(_gp_tmdb_id) if _gp_tmdb_id else None
                    item_data["grandparent_tvdb_id"] = plex_client.extract_tvdb_id(grandparent_guids)
                    item_data["grandparent_imdb_id"] = plex_client.extract_imdb_id(grandparent_guids)

                    try:
                        item_media = await find_or_create_media_plex(
                            item_data, db, api_key=tmdb_key, conn=conn, user_id=user.id
                        )
                        if item_media:
                            created_file = await _ensure_collection_entry(
                                db, user.id, item_media.id, CollectionSource.plex,
                                item_rating_key, item_quality,
                                connection_id=conn.id if conn else None,
                            )
                            if created_file:
                                new_plex_items.append((item_rating_key, item_media))
                    except Exception as e:
                        print(f"  library.new batch: failed to process item {item_rating_key}: {e}")
            else:
                media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=conn, user_id=user.id)
                quality = data.get("quality") or {}
                if (not quality.get("resolution") or not quality.get("audio_languages")) and conn:
                    item = await plex_client.get_item(conn.url, conn.token, data["plex_rating_key"])
                    if item:
                        quality = plex_client.extract_quality(item.get("Media", []))
                if media:
                    created_file = await _ensure_collection_entry(
                        db, user.id, media.id, CollectionSource.plex, data["plex_rating_key"], quality,
                        connection_id=conn.id if conn else None,
                    )
                    if created_file:
                        new_plex_items.append((data["plex_rating_key"], media))
            await db.commit()
            for rating_key, new_media in new_plex_items:
                try:
                    await _push_watched_for_new_item(db, user.id, conn, rating_key, [new_media])
                except Exception as e:
                    print(f"  library.new: watched push-back failed for {rating_key}: {e}")

    elif event == "library.update":
        if not conn or conn.sync_collection:
            section_id = data.get("library_section_id")
            if section_id and conn:
                sel_result = await db.execute(
                    select(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id)
                )
                selected_keys = {row.library_key for row in sel_result.scalars().all()}
                if selected_keys and section_id not in selected_keys:
                    return {"status": "ignored", "reason": f"library section {section_id} not in sync selection"}

            media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=conn, user_id=user.id)
            if media is None:
                return {"status": "ignored", "reason": "could not identify media"}

            quality = data.get("quality") or {}
            if (not quality.get("resolution") or not quality.get("audio_languages")) and conn:
                import core.plex as plex_client
                item = await plex_client.get_item(conn.url, conn.token, data["plex_rating_key"])
                if item:
                    quality = plex_client.extract_quality(item.get("Media", []))

            old_files_result = await db.execute(
                select(CollectionFile)
                .join(Collection)
                .where(
                    CollectionFile.source == CollectionSource.plex,
                    CollectionFile.source_id == data["plex_rating_key"],
                    Collection.user_id == user.id,
                    Collection.media_id != media.id,
                )
            )
            for old_file in old_files_result.scalars().all():
                old_collection_id = old_file.collection_id
                await db.delete(old_file)
                await db.flush()
                remaining = await db.execute(
                    select(func.count(CollectionFile.id)).where(
                        CollectionFile.collection_id == old_collection_id
                    )
                )
                if remaining.scalar() == 0:
                    old_coll = await db.get(Collection, old_collection_id)
                    if old_coll:
                        await db.delete(old_coll)

            await _ensure_collection_entry(
                db, user.id, media.id, CollectionSource.plex, data["plex_rating_key"], quality,
                connection_id=conn.id if conn else None,
            )
            await db.commit()

    return {"status": "ok", "event": event, "title": data["title"]}


async def _handle_plex_scrobble_webhook(request: Request, db: AsyncSession, api_key: str, connection_id: int):
    user_result = await db.execute(select(User).where(User.api_key == api_key))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key")

    try:
        form = await request.form()
    except Exception as e:
        return {"status": "error", "reason": f"form parse failed: {e}"}

    raw_payload = form.get("payload")
    if not raw_payload:
        return {"status": "ignored", "reason": "no payload field"}

    try:
        payload = json.loads(str(raw_payload))
    except (json.JSONDecodeError, TypeError):
        return {"status": "ignored", "reason": "invalid JSON"}

    event = payload.get("event", "unknown")

    data = webhook_payloads.parse_plex_payload(payload)
    if not data:
        return {"status": "ignored"}

    conn = await _get_scrobble_connection_by_id(db, user.id, connection_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Scrobble connection not found")

    account_title = data.get("account_title", "")
    if account_title and conn.server_username:
        if account_title.lower() != conn.server_username.strip().lower():
            return {"status": "ignored", "reason": f"event for plex user '{account_title}' does not match connection '{conn.server_username}'"}

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))
    settings = settings_result.scalar_one_or_none()
    window_minutes = dedup_window_from_settings(settings)
    tmdb_key = await settings_store.get_effective_tmdb_key(db, settings)

    session_key = f"plex:scrobble:{user.id}:{data['session_key']}"
    # See _duplicated_by_full_connection's docstring (#312) - guards only the
    # outbound scrobble dispatch below, not local session/watch tracking.
    is_duplicate = await _duplicated_by_full_connection(db, "plex", user.id, data["session_key"])

    if event in ("media.play", "media.resume", "media.pause", "media.stop", "media.scrobble"):
        if _is_duplicate_webhook_delivery(f"{session_key}:{event}"):
            return {"status": "ignored", "reason": "duplicate webhook delivery"}
        media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=None, user_id=user.id)
        if media is None:
            return {"status": "ignored", "reason": "episode could not be identified (no season/episode/tmdb_id)"}

    if event == "media.play":
        if conn.sync_playback:
            session = await _get_or_open_session(db, session_key, "plex", user.id, media.id)
            session.state = "playing"
            session.updated_at = datetime.utcnow()
            if data["progress_percent"] > 0:
                session.progress_percent = data["progress_percent"]
                session.progress_seconds = data["progress_seconds"]
            await _backfill_plex_runtime(db, media, data, None, tmdb_key)
            await _backfill_credits_stingers(db, media, tmdb_key)
            await db.commit()
        if not is_duplicate:
            await scrobble_delivery.forward(settings, media, "start", data["progress_percent"], db=db)

    elif event == "media.resume":
        media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=None, user_id=user.id)
        if media is None:
            return {"status": "ignored", "reason": "episode could not be identified (no season/episode/tmdb_id)"}
        if conn.sync_playback:
            session = await _get_or_open_session(db, session_key, "plex", user.id, media.id)
            session.state = "playing"
            session.progress_percent = data["progress_percent"]
            session.progress_seconds = data["progress_seconds"]
            session.updated_at = datetime.utcnow()
            await _backfill_plex_runtime(db, media, data, None, tmdb_key)
            await _backfill_credits_stingers(db, media, tmdb_key)
            await db.commit()
        if not is_duplicate:
            await scrobble_delivery.forward(settings, media, "start", data["progress_percent"], db=db)

    elif event == "media.pause":
        if conn.sync_playback:
            result = await db.execute(
                select(PlaybackSession).where(PlaybackSession.session_key == session_key)
            )
            session = result.scalar_one_or_none()
            if session:
                session.state = "paused"
                session.progress_percent = data["progress_percent"]
                session.progress_seconds = data["progress_seconds"]
                session.updated_at = datetime.utcnow()
                await _backfill_plex_runtime(db, media, data, None, tmdb_key)
                await _backfill_credits_stingers(db, media, tmdb_key)
                await db.commit()
        if not is_duplicate:
            await scrobble_delivery.forward(settings, media, "pause", data["progress_percent"], db=db)

    elif event == "media.stop":
        session = await _close_session(db, session_key)
        progress_percent = data["progress_percent"] or (session.progress_percent if session else 0.0)
        if conn.sync_playback:
            progress_seconds = data["progress_seconds"] or (session.progress_seconds if session else 0)
            if conn.sync_watched and progress_percent > 0.05:
                await _write_watch_event(db, user.id, media.id, progress_percent, progress_seconds, progress_percent >= 0.90, window_minutes)
        await _backfill_plex_runtime(db, media, data, None, tmdb_key)
        await _backfill_credits_stingers(db, media, tmdb_key)
        if conn.sync_collection:
            quality = data.get("quality")
            await _ensure_collection_entry(
                db, user.id, media.id, CollectionSource.plex, data["plex_rating_key"], quality,
                # `conn` is a ScrobbleConnection, not a media_server_connections
                # row - collection_files.connection_id is FK'd to the latter and
                # a scrobble-only connection has no row there, so leave it NULL
                # (passing conn.id here FK-crashed the whole webhook - #339).
                connection_id=None,
            )
        await db.commit()
        if not is_duplicate:
            await scrobble_delivery.forward(settings, media, "stop", progress_percent, db=db)

    elif event == "media.scrobble":
        if conn.sync_watched:
            await _write_watch_event(db, user.id, media.id, 1.0, data["progress_seconds"], True, window_minutes)
        if conn.sync_collection:
            quality = data.get("quality")
            await _ensure_collection_entry(
                db, user.id, media.id, CollectionSource.plex, data["plex_rating_key"], quality,
                connection_id=None,  # scrobble connection, not a media-server row (#339)
            )
        await db.commit()

    # library.new fires once, right when a title is added Ã¢â‚¬â€ often long before
    # anyone plays it, so "add to collection" can't wait on a playback event
    # (see #129). Unlike the full Plex connection's library.new handler, there's
    # no server URL/token here to re-fetch or check library selection against,
    # but parse_plex_payload already extracts everything needed (Guid array,
    # quality) straight from the webhook body itself.
    elif event == "library.new":
        if conn.sync_collection:
            media = await find_or_create_media_plex(data, db, api_key=tmdb_key, conn=None, user_id=user.id)
            if media:
                quality = data.get("quality")
                await _ensure_collection_entry(
                    db, user.id, media.id, CollectionSource.plex, data["plex_rating_key"], quality,
                    connection_id=None,  # scrobble connection, not a media-server row (#339)
                )
                await db.commit()

    return {"status": "ok", "event": event, "title": data["title"]}
