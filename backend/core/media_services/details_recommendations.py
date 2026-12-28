# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.get("/{type}/{tmdb_id}")
@reader(type='movie')
async def get_media_details(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Unified endpoint for Movies and Episodes details."""
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    if not settings_store.check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    metadata_lang = await get_user_metadata_language(db, effective_user_id)

    detail_settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == effective_user_id))
    detail_settings = detail_settings_q.scalar_one_or_none()
    dropped_movie_ids = set(detail_settings.dropped_movies or []) if detail_settings else set()

    try:
        # 1. Fetch from TMDB
        if type == MediaType.movie:
            from core.media_details import tmdb_movie_snapshot

            await db.commit()
            data = await tmdb.get_movie(tmdb_id, api_key=tmdb_key, language=metadata_lang,
                                        load_local=partial(tmdb_movie_snapshot, db.bind))
        elif type == MediaType.episode:
            # Look up the episode in the local DB to find its show context
            ep_result = await db.execute(
                select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.episode)
            )
            local_ep = ep_result.scalars().first()

            if local_ep is None or local_ep.show_id is None:
                raise HTTPException(
                    status_code=404,
                    detail="Episode not found — play it via Plex/Jellyfin first so it can be enriched with show context",
                )

            if local_ep.season_number is None or local_ep.episode_number is None:
                raise HTTPException(
                    status_code=404,
                    detail="Episode is missing season/episode numbers — try refreshing metadata from the show page",
                )

            show_result = await db.execute(select(ShowModel).where(ShowModel.id == local_ep.show_id))
            show = show_result.scalar_one_or_none()
            if show is None:
                raise HTTPException(status_code=404, detail="Show not found for this episode")

            await db.commit()
            ep_data = await tmdb.get_episode(
                show.tmdb_id, local_ep.season_number, local_ep.episode_number,
                api_key=tmdb_key, language=metadata_lang,
            )
            ep_state: dict = {"tmdb_id": tmdb_id, "type": "episode"}
            await media_presentation.enrich_with_state(db, effective_user_id, [ep_state])
            # Store translation for library browsing
            if metadata_lang:
                await upsert_media_translation(
                    db, local_ep.id, metadata_lang,
                    ep_data.get("name") or local_ep.title,
                    ep_data.get("overview"),
                    None,
                    ep_data.get("still_path"),
                )
                await db.commit()
            # Check local info for library tags
            library_info = None
            playable = False
            if local_ep:
                coll_q = (
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(Collection.media_id == local_ep.id, Collection.user_id == effective_user_id)
                    # Rows from sources with no file details (Nuvio, Stremio) carry no
                    # quality at all, so keep them behind real files or the badge blanks out.
                    .order_by(CollectionFile.resolution.is_(None).asc(), CollectionFile.added_at.desc())
                )
                coll_res = await db.execute(coll_q)
                coll_files = coll_res.scalars().all()
                playable = any(
                    coll_file.source in _PLAYABLE_COLLECTION_SOURCES
                    and coll_file.connection_id is not None
                    and coll_file.source_id is not None
                    for coll_file in coll_files
                )
                coll_file = coll_files[0] if coll_files else None
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

            return {
                "id": local_ep.id,
                "tmdb_id": tmdb_id,
                "type": "episode",
                "title": ep_data.get("name") or local_ep.title,
                "overview": ep_data.get("overview") or local_ep.overview,
                "poster_path": tmdb.poster_url(ep_data.get("still_path"), size="w780"),
                "backdrop_path": show.backdrop_path,
                "release_date": ep_data.get("air_date"),
                "tmdb_rating": ep_data.get("vote_average"),
                "runtime": ep_data.get("runtime"),
                "season_number": local_ep.season_number,
                "episode_number": local_ep.episode_number,
                "show_title": show.title,
                "show_tmdb_id": show.tmdb_id,
                "show_poster_path": show.poster_path,
                "show_backdrop_path": show.backdrop_path,
                "directors": [
                    {"tmdb_id": c.get("id"), "name": c.get("name")}
                    for c in (ep_data.get("credits") or {}).get("crew", [])
                    if c.get("job") == "Director"
                ],
                "cast": [
                    {
                        "tmdb_id": c.get("id"),
                        "name": c.get("name"),
                        "character": c.get("character"),
                        "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185"),
                    }
                    for c in (ep_data.get("credits") or {}).get("cast", [])[:12]
                ],
                "genres": (show.tmdb_data or {}).get("genres", []),
                "in_library": ep_state.get("in_library", False),
                "playable": playable,
                "watched": ep_state.get("watched", False),
                "in_lists": ep_state.get("in_lists", []),
                "user_rating": ep_state.get("user_rating"),
                "play_count": ep_state.get("play_count", 0),
                "library": library_info,
            }
        else:
            raise HTTPException(
                status_code=400, detail="Use /shows/{tmdb_id} for series"
            )

        # 2. Check local info — aggregate across ALL Media rows for this tmdb_id so
        # that a manually-matched movie whose CollectionFile lives on a different row
        # (e.g. Emby stub vs Trakt row) is still surfaced correctly.
        query = select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        result = await db.execute(query)
        all_media = result.scalars().all()
        media = all_media[0] if all_media else None
        all_media_ids = [m.id for m in all_media]

        local_info = {"in_library": False, "playable": False, "library": None, "id": None}
        if all_media:
            local_info["in_library"] = True
            local_info["id"] = media.id
            if data.get("adult", False):
                needs_commit = False
                for m in all_media:
                    if not m.adult:
                        m.adult = True
                        needs_commit = True
                if needs_commit:
                    await db.commit()
            coll_q = (
                select(CollectionFile)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .where(Collection.media_id.in_(all_media_ids), Collection.user_id == effective_user_id)
                # Rows from sources with no file details (Nuvio, Stremio) carry no
                # quality at all, so keep them behind real files or the badge blanks out.
                .order_by(CollectionFile.resolution.is_(None).asc(), CollectionFile.added_at.desc())
            )
            coll_res = await db.execute(coll_q)
            coll_files = coll_res.scalars().all()
            local_info["playable"] = any(
                coll_file.source in _PLAYABLE_COLLECTION_SOURCES
                and coll_file.connection_id is not None
                and coll_file.source_id is not None
                for coll_file in coll_files
            )
            coll_file = coll_files[0] if coll_files else None
            if coll_file:
                local_info["library"] = {
                    "resolution": coll_file.resolution,
                    "video_codec": coll_file.video_codec,
                    "audio_codec": coll_file.audio_codec,
                    "audio_channels": coll_file.audio_channels,
                    "audio_languages": coll_file.audio_languages,
                    "subtitle_languages": coll_file.subtitle_languages,
                }

        # Store translation for library browsing
        if metadata_lang and local_info.get("id"):
            await upsert_media_translation(
                db, local_info["id"], metadata_lang,
                data.get("title") or data.get("name"),
                data.get("overview"),
                data.get("tagline"),
                data.get("poster_path"),
            )
            await db.commit()

        # 3. Format Merged Response
        production_companies = [
            {
                "id": c["id"],
                "name": c["name"],
                "logo_path": tmdb.poster_url(c.get("logo_path"), size="w500")
                if c.get("logo_path")
                else None,
                "origin_country": c.get("origin_country"),
            }
            for c in data.get("production_companies", [])
        ]

        state_item: dict = {"tmdb_id": tmdb_id, "type": type.value}
        raw_coll = data.get("belongs_to_collection") if type == MediaType.movie else None

        # DB operations must run sequentially — async session doesn't support concurrent use
        await media_presentation.enrich_with_state(db, effective_user_id, [state_item])
        where_to_watch = await media_presentation.get_where_to_watch(db, effective_user_id, tmdb_id, MediaType.movie, media=media, tmdb_key=tmdb_key)
        coll_data = await tmdb.get_collection(raw_coll["id"], api_key=tmdb_key) if raw_coll else None

        collection = None
        if coll_data:
            collection = {
                "id": coll_data.get("id"),
                "name": coll_data.get("name"),
                "poster_path": tmdb.poster_url(coll_data.get("poster_path")),
                "backdrop_path": tmdb.poster_url(
                    coll_data.get("backdrop_path"), size="original"
                ),
                "parts": [
                    {
                        "tmdb_id": p.get("id"),
                        "title": p.get("title"),
                        "type": MediaType.movie,
                        "poster_path": tmdb.poster_url(p.get("poster_path")),
                        "release_date": p.get("release_date"),
                        "overview": p.get("overview"),
                        "adult": p.get("adult", False),
                    }
                    for p in coll_data.get("parts", [])
                ],
            }

        if collection and collection.get("parts"):
            await media_presentation.enrich_with_state(db, effective_user_id, collection["parts"])

        has_mid_credits_scene, has_post_credits_scene = tmdb.extract_credits_stingers(data)

        return {
            **local_info,
            "tmdb_id": tmdb_id,
            "type": type,
            "dropped": local_info["id"] in dropped_movie_ids if local_info["id"] else False,
            "watched": state_item.get("watched", False),
            "in_lists": state_item.get("in_lists", []),
            "user_rating": state_item.get("user_rating"),
            "play_count": state_item.get("play_count", 0),
            "in_library": state_item.get("in_library", local_info["in_library"]),
            "collection_pct": state_item.get("collection_pct", 100 if local_info["in_library"] else 0),
            "is_monitored": state_item.get("is_monitored", False),
            "request_enabled": state_item.get("request_enabled", False),
            "request_status": state_item.get("request_status"),
            "title": data.get("title") or data.get("name"),
            "original_title": data.get("original_title") or data.get("original_name"),
            "overview": data.get("overview") or (media.overview if media else None),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(
                data.get("backdrop_path"), size="original"
            ),
            "release_date": data.get("release_date") or data.get("first_air_date"),
            "tmdb_rating": data.get("vote_average"),
            "tagline": data.get("tagline"),
            "runtime": data.get("runtime"),
            "status": data.get("status"),
            "genres": [g["name"] for g in data.get("genres", [])],
            "original_language": data.get("original_language"),
            "age_rating": media_presentation._extract_movie_certification(data),
            "release_dates": media_presentation._extract_movie_release_dates(data),
            "imdb_id": data.get("imdb_id"),
            "adult": data.get("adult", False),
            "has_mid_credits_scene": has_mid_credits_scene,
            "has_post_credits_scene": has_post_credits_scene,
            "collection": collection,
            "production_companies": production_companies,
            "directors": [
                {"tmdb_id": c["id"], "name": c["name"]}
                for c in data.get("credits", {}).get("crew", [])
                if c.get("job") == "Director"
            ],
            "cast": [
                {
                    "tmdb_id": c["id"],
                    "name": c["name"],
                    "character": c.get("character", ""),
                    "profile_path": tmdb.poster_url(c.get("profile_path")),
                }
                for c in data.get("credits", {}).get("cast", [])[:12]
            ],
            "where_to_watch": where_to_watch,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"TMDB Media not found: {e}")

@router.get("/{type}/{tmdb_id}/recommendations")
async def get_media_recommendations(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Fetch movie/series recommendations from TMDB and enrich with state."""
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
    if not settings_store.check_tmdb_key(tmdb_key):
        return {"results": []}

    try:
        if type == MediaType.movie:
            data = await tmdb.get_movie(tmdb_id, api_key=tmdb_key)
        else:
            data = await tmdb.get_show(tmdb_id, api_key=tmdb_key)

        recs_raw = data.get("recommendations", {}).get("results", [])[:12]

        # Dropped items must never come back as a recommendation (#117).
        dropped_movie_ids, dropped_show_ids = await media_presentation._dropped_tmdb_ids(db, effective_user_id)
        dropped_rec_tmdb_ids = dropped_movie_ids if type == MediaType.movie else dropped_show_ids
        if dropped_rec_tmdb_ids:
            recs_raw = [r for r in recs_raw if r.get("id") not in dropped_rec_tmdb_ids]

        recommendations = [
            {
                "id": None,
                "tmdb_id": r["id"],
                "type": type.value,
                "title": r.get("title") or r.get("name"),
                "original_title": r.get("original_title") or r.get("original_name"),
                "overview": r.get("overview"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("release_date") or r.get("first_air_date"),
                "tmdb_rating": r.get("vote_average"),
                "adult": r.get("adult", False),
            }
            for r in recs_raw
        ]
        await media_presentation.enrich_with_state(db, effective_user_id, recommendations)
        return {"results": recommendations}
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Failed to load recommendations for %s %s: %s", type.value, tmdb_id, exc)
        raise HTTPException(status_code=502, detail="Failed to load recommendations") from exc

