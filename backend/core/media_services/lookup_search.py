# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

async def _intent_tmdb_search(search, query, *, page=1, api_key=None, year=None, language=None):
    """Use at most two close correction requests after a weak first page."""
    from core.catalog_search import fuzzy_remote_terms, is_close_title_match, search_rank

    data = await search(query, page=page, year=year, api_key=api_key, language=language)
    if page != 1:
        return data
    rows = list(data.get('results') or [])
    if any(search_rank(query, row) >= 35 for row in rows):
        return data
    responses = await asyncio.gather(
        *(search(term, page=1, year=year, api_key=api_key, language=language)
          for term in fuzzy_remote_terms(query)[:2]), return_exceptions=True)
    for response in responses:
        if isinstance(response, dict):
            rows.extend(row for row in response.get('results') or []
                        if is_close_title_match(query, row.get('title') or row.get('name') or ''))
    unique = {row.get('id'): row for row in rows if row.get('id')}
    data = {**data, 'results': sorted(unique.values(),
        key=lambda row: search_rank(query, row), reverse=True),
        'total_results': max(data.get('total_results', 0), len(unique))}
    return data

async def _intent_named_search(search, query, *, page=1, api_key=None, field='name'):
    """Apply bounded typo recovery to people and studio provider searches."""
    from core.catalog_search import fuzzy_remote_terms, is_close_title_match, search_rank

    data = await search(query, page=page, api_key=api_key)
    rows = list(data.get('results') or [])
    if page != 1 or any(search_rank(query, {field: row.get(field),
                                            'popularity': row.get('popularity')}) >= 35
                       for row in rows):
        return data
    responses = await asyncio.gather(
        *(search(term, page=1, api_key=api_key) for term in fuzzy_remote_terms(query)[:2]),
        return_exceptions=True)
    for response in responses:
        if isinstance(response, dict):
            rows.extend(row for row in response.get('results') or []
                        if is_close_title_match(query, row.get(field) or ''))
    unique = {row.get('id'): row for row in rows if row.get('id')}
    return {**data, 'results': sorted(unique.values(),
        key=lambda row: search_rank(query, {field: row.get(field),
                                            'popularity': row.get('popularity')}), reverse=True),
        'total_results': max(data.get('total_results', 0), len(unique))}

@router.get("")
async def list_media(
    type: MediaType | None = Query(None),
    sort: str = Query(default="created_at"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    genre: list[str] = Query(default=[]),
    year: list[int] = Query(default=[]),
    watched: list[str] = Query(default=[]),
    # in_list = in|out: membership of any of the user's lists (#255).
    in_list: str | None = Query(None),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    offset = (page - 1) * page_size

    filters = [Collection.user_id == current_user.id]
    if in_list in ("in", "out"):
        in_list_exists = (
            select(ListItem.id)
            .join(UserList, UserList.id == ListItem.list_id)
            .where(ListItem.media_id == Media.id, UserList.user_id == current_user.id)
            .exists()
        )
        filters.append(in_list_exists if in_list == "in" else ~in_list_exists)
    if type:
        filters.append(Media.media_type == type)
    if genre:
        filters.append(or_(*[
            sa_cast(Media.tmdb_data["genres"], Text).contains(f'"{g}"') for g in genre
        ]))
    if year:
        filters.append(or_(*[Media.release_date.like(f'{y}%') for y in year]))
    watched_states = set(watched)
    if watched_states and watched_states != {"watched", "unwatched"}:
        watched_exists = (
            select(WatchEvent.id)
            .where(WatchEvent.media_id == Media.id, WatchEvent.user_id == current_user.id, WatchEvent.completed == True)
            .exists()
        )
        filters.append(watched_exists if "watched" in watched_states else ~watched_exists)

    base_query = (
        select(Media)
        .options(joinedload(Media.show))
        .join(Collection, Collection.media_id == Media.id)
        .where(*filters)
    )

    # Count total
    count_query = (
        select(func.count())
        .select_from(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(*filters)
    )
    total_result = await db.execute(count_query)
    total_count = total_result.scalar_one()
    total_pages = (total_count + page_size - 1) // page_size

    # Sort and Paginate
    # Every sort here is paginated, so each one needs a unique final key or rows
    # shift between pages and items get shown twice or skipped entirely.
    if sort == "last_watched":
        last_watched_sq = (
            select(WatchEvent.media_id, func.max(WatchEvent.watched_at).label("last_watched_at"))
            .where(WatchEvent.user_id == current_user.id)
            .group_by(WatchEvent.media_id)
            .subquery()
        )
        query = (
            base_query
            .outerjoin(last_watched_sq, last_watched_sq.c.media_id == Media.id)
            .order_by(last_watched_sq.c.last_watched_at.desc().nulls_last(), Media.id.desc())
            .offset(offset).limit(page_size)
        )
    else:
        sort_map = {
            "rating": Media.tmdb_rating.desc().nulls_last(),
            "release_date": Media.release_date.desc().nulls_last(),
            "title": func.lower(Media.title).asc(),
            "created_at": Collection.added_at.desc(),
        }
        order = sort_map.get(sort, Collection.added_at.desc())
        query = base_query.order_by(order, Media.id.desc()).offset(offset).limit(page_size)
    result = await db.execute(query)
    items = result.scalars().all()

    results = [media_presentation.format_media(m) for m in items]
    await media_presentation.enrich_with_state(db, current_user.id, results)
    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        media_ids = [r["id"] for r in results if r.get("id")]
        translations = await get_media_translations(db, media_ids, lang)
        apply_translations(results, translations)
    return {
        "page": page,
        "page_size": page_size,
        "total_results": total_count,
        "total_pages": total_pages,
        "results": results,
    }

@router.get("/years")
async def list_media_years(
    type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Distinct release years present in the user's collection, for the year filter."""
    result = await db.execute(
        select(func.substr(Media.release_date, 1, 4))
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == type,
            Media.release_date.isnot(None),
            Media.release_date != "",
        )
        .distinct()
    )
    years = sorted(
        {int(row[0]) for row in result.all() if row[0] and row[0].isdigit()},
        reverse=True,
    )
    return {"years": years}

@router.get("/find-by-imdb")
async def find_by_imdb(
    imdb_id: str = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Resolve an IMDB ID to a TMDB TV show via the TMDB /find endpoint."""
    imdb_id = imdb_id.strip()
    if not imdb_id.startswith("tt"):
        raise HTTPException(status_code=400, detail="Invalid IMDB ID — must start with 'tt'")
    tmdb_key = await settings_store.get_user_tmdb_key(db, current_user.id)
    if not settings_store.check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=400, detail="TMDB API key required")
    try:
        data = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TMDB lookup failed: {e}")
    return [
        {
            "tmdb_id": r["id"],
            "title": r.get("name") or r.get("original_name"),
            "first_air_date": r.get("first_air_date"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
        }
        for r in data.get("tv_results", [])
    ]

@router.get("/search-tvdb")
async def search_tvdb(
    q: str = Query(..., min_length=2),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    from core import tvdb as tvdb_client

    api_key = await settings_store.get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    try:
        results = await tvdb_client.search_series(q, api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB search failed: {e}")
    return results

async def _apply_search_translations(db: AsyncSession, user_id: int, items: list[dict], lang: str | None) -> None:
    """Overlay the user's stored metadata-language translations onto library
    rows in search results, so a French profile doesn't see English titles (#417)."""
    if not lang:
        return
    media_ids = [i["id"] for i in items if i.get("id")]
    if media_ids:
        apply_translations(items, await get_media_translations(db, media_ids, lang))

@router.get("/search")
@reader
async def search_media(
    q: str = Query(..., min_length=2),
    type: str | None = Query(None),
    year: int | None = Query(None),
    page: int = Query(1, ge=1),
    in_library: bool = Query(False),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    if current_user is None:
        await media_presentation.require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    lang = await get_user_metadata_language(db, effective_user_id)

    valid_types = {m.value for m in MediaType} | {"person", "collection", "network", "studio"}
    if type is not None and type not in valid_types:
        type = None

    # Collection search: TMDB only, no local DB
    if type == "collection":
        tmdb_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
        if not settings_store.check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await tmdb.search_collection(q, page=page, api_key=tmdb_key)
            collections = [
                {
                    "id": None,
                    "tmdb_id": c.get("id"),
                    "type": "collection",
                    "title": c.get("name"),
                    "poster_path": tmdb.poster_url(c.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(c.get("backdrop_path"), size="w1280"),
                    "overview": c.get("overview"),
                    "in_library": False,
                }
                for c in data.get("results", [])
            ]
        except Exception as e:
            print(f"TMDB collection search error: {e}")
            collections = []
            data = {}
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", 0),
            "results": collections,
        }

    # People search: TMDB only, no local DB
    if type == "person":
        tmdb_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
        if not settings_store.check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await _intent_named_search(tmdb.search_people, q, page=page,
                                              api_key=tmdb_key)
            people = [
                {
                    "id": None,
                    "tmdb_id": p.get("id"),
                    "type": "person",
                    "title": p.get("name"),
                    "poster_path": tmdb.poster_url(p.get("profile_path")),
                    "known_for_department": p.get("known_for_department"),
                    "in_library": False,
                }
                for p in data.get("results", [])
                if remote_person_kind(p) is not None
            ]
        except Exception as e:
            print(f"TMDB people search error: {e}")
            people = []
            data = {}
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", 0),
            "results": people,
        }

    # Studio (production company) search: TMDB /search/company. Results link to
    # the /studio/{id} browse page.
    if type == "studio":
        tmdb_key = await settings_store.get_user_tmdb_key(db, effective_user_id)
        if not settings_store.check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await _intent_named_search(tmdb.search_company, q, page=page,
                                              api_key=tmdb_key)
        except Exception as e:
            print(f"TMDB company search error: {e}")
            data = {}
        studios = [
            {
                "id": None,
                "tmdb_id": c.get("id"),
                "type": "studio",
                "title": c.get("name"),
                "logo_path": tmdb.poster_url(c.get("logo_path")) if c.get("logo_path") else None,
                "origin_country": c.get("origin_country") or None,
                "in_library": False,
            }
            for c in data.get("results", [])
            if c.get("id")
        ]
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", len(studios)),
            "results": studios,
        }

    # Network search: TMDB has no network-search endpoint, so match a curated
    # list of major networks (core/networks.py) unioned with the networks
    # actually attached to shows in the local DB. Results link to /network/{id}.
    if type == "network":
        db_rows = await db.execute(
            text(
                """
                SELECT (n->>'id')::int AS id,
                       max(n->>'name') AS name,
                       max(n->>'logo_path') AS logo_path,
                       max(n->>'origin_country') AS origin_country,
                       count(*) AS shows
                FROM shows, jsonb_array_elements(coalesce(tmdb_data->'networks', '[]'::jsonb)) n
                WHERE n->>'id' IS NOT NULL AND n->>'name' ILIKE :pat
                GROUP BY 1
                ORDER BY shows DESC
                LIMIT 60
                """
            ),
            {"pat": f"%{q}%"},
        )
        by_id: dict[int, dict] = {}
        for row in db_rows:
            logo = row.logo_path
            by_id[row.id] = {
                "id": None,
                "tmdb_id": row.id,
                "type": "network",
                "title": row.name,
                "logo_path": (logo if (logo or "").startswith("http") else tmdb.poster_url(logo)) if logo else None,
                "origin_country": row.origin_country or None,
                "in_library": False,
                "_shows": row.shows,
            }
        for cur in search_curated_networks(q):
            by_id.setdefault(
                cur["id"],
                {
                    "id": None,
                    "tmdb_id": cur["id"],
                    "type": "network",
                    "title": cur["name"],
                    "logo_path": None,
                    "origin_country": cur.get("origin_country") or None,
                    "in_library": False,
                    "_shows": 0,
                },
            )
        networks = sorted(by_id.values(), key=lambda n: (-n["_shows"], n["title"].lower()))
        for n in networks:
            n.pop("_shows", None)
        return {
            "page": 1,
            "total_pages": 1,
            "total_results": len(networks),
            "results": networks,
        }

    # Episode search: local DB only (TMDB has no episode search endpoint)
    if type == MediaType.episode:
        db_query = (
            select(Media)
            .options(joinedload(Media.show))
            .join(Collection, Collection.media_id == Media.id)
            .where(Collection.user_id == effective_user_id)
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .where(Media.media_type == MediaType.episode)
            .distinct()
            .limit(50)
        )
        result = await db.execute(db_query)
        items = result.scalars().all()
        formatted = [media_presentation.format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        await _apply_search_translations(db, effective_user_id, formatted, lang)
        return {"page": 1, "total_pages": 1, "total_results": len(formatted), "results": formatted}

    # Collection-only filter: search local DB, skip TMDB entirely
    if in_library:
        PAGE_SIZE = 24
        lib_q = (
            select(Media)
            .options(joinedload(Media.show))
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == effective_user_id,
                or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")),
            )
        )
        if type and type in {m.value for m in MediaType}:
            lib_q = lib_q.where(Media.media_type == type)
        else:
            lib_q = lib_q.where(Media.media_type != MediaType.episode)
        count_result = await db.execute(select(func.count()).select_from(lib_q.subquery()))
        total = count_result.scalar_one()
        lib_q = lib_q.order_by(Media.title).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
        items_result = await db.execute(lib_q)
        items = items_result.scalars().all()
        formatted = [media_presentation.format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        await _apply_search_translations(db, effective_user_id, formatted, lang)
        return {
            "page": page,
            "total_pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            "total_results": total,
            "results": formatted,
        }

    tmdb_key = await settings_store.get_user_tmdb_key(db, effective_user_id)

    # No TMDB key: fall back to local title search
    if not settings_store.check_tmdb_key(tmdb_key):
        db_query = (
            select(Media)
            .options(joinedload(Media.show))
            .join(Collection, Collection.media_id == Media.id)
            .where(Collection.user_id == effective_user_id)
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .distinct()
            .limit(30)
        )
        if type:
            db_query = db_query.where(Media.media_type == type)
        else:
            db_query = db_query.where(Media.media_type != MediaType.episode)
        result = await db.execute(db_query)
        items = result.scalars().all()
        formatted = [media_presentation.format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        await _apply_search_translations(db, effective_user_id, formatted, lang)
        return {"page": 1, "total_pages": 1, "total_results": len(formatted), "results": formatted}

    # 1. Search TMDB (primary source for ordering)
    # Keep the database pool available while waiting for a cold provider result.
    await db.commit()
    raw_results = []
    total_pages = 1
    total_results = 0
    try:
        if type == MediaType.movie:
            data = await _intent_tmdb_search(tmdb.search_movies, q, page=page, year=year,
                                             api_key=tmdb_key, language=lang)
            raw_results = data.get("results", [])
            for res in raw_results:
                res["media_type"] = "movie"
            total_pages = data.get("total_pages", 1)
            total_results = data.get("total_results", 0)
        elif type == MediaType.series:
            data = await _intent_tmdb_search(tmdb.search_shows, q, page=page, year=year,
                                             api_key=tmdb_key, language=lang)
            raw_results = data.get("results", [])
            for res in raw_results:
                res["media_type"] = "tv"
            total_pages = data.get("total_pages", 1)
            total_results = data.get("total_results", 0)
        else:
            # "All": movies + shows + people, interleaved by TMDB popularity score
            movie_data, show_data, people_data = await asyncio.gather(
                _intent_tmdb_search(tmdb.search_movies, q, page=page, api_key=tmdb_key, language=lang),
                _intent_tmdb_search(tmdb.search_shows, q, page=page, api_key=tmdb_key, language=lang),
                _intent_named_search(tmdb.search_people, q, page=page, api_key=tmdb_key),
            )
            movie_results = movie_data.get("results", [])
            for res in movie_results:
                res["media_type"] = "movie"
            show_results = show_data.get("results", [])
            for res in show_results:
                res["media_type"] = "tv"
            people_results = [person for person in people_data.get("results", [])
                              if remote_person_kind(person) is not None]
            for res in people_results:
                res["media_type"] = "person"
            # Interleave by popularity so relevance is preserved across all three lists
            raw_results = sorted(
                movie_results + show_results + people_results,
                key=lambda x: x.get("popularity", 0),
                reverse=True,
            )
            total_pages = max(
                movie_data.get("total_pages", 1),
                show_data.get("total_pages", 1),
                people_data.get("total_pages", 1),
            )
            total_results = (
                movie_data.get("total_results", 0)
                + show_data.get("total_results", 0)
                + people_data.get("total_results", 0)
            )
    except Exception as e:
        print(f"TMDB search error: {e}")

    # 2. Check which TMDB results are in the local library.
    # Must filter by media_type: TMDB movie/show IDs are in separate namespaces but the
    # integers can collide with episode tmdb_ids in the local DB, corrupting the map.
    tmdb_ids_on_page = [res.get("id") for res in raw_results if res.get("id")]
    local_map: dict[tuple[int, str], Media] = {}
    if tmdb_ids_on_page:
        local_q = (
            select(Media)
            .options(joinedload(Media.show))
            .where(Media.tmdb_id.in_(tmdb_ids_on_page))
        )
        if type == MediaType.movie:
            local_q = local_q.where(Media.media_type == MediaType.movie)
        elif type == MediaType.series:
            local_q = local_q.where(Media.media_type == MediaType.series)
        else:
            # "All" search: only movies and series — episodes have their own separate tab
            local_q = local_q.where(Media.media_type.in_([MediaType.movie, MediaType.series]))
        local_result = await db.execute(local_q)
        local_map = {(m.tmdb_id, m.media_type.value): m for m in local_result.scalars().all()}

    # 3. Build enriched list preserving TMDB relevance order
    enriched = []
    seen_tmdb_ids = set()
    for res in raw_results:
        tmdb_id = res.get("id")
        media_type = res.get("media_type")
        if media_type == "tv":
            media_type = "series"
        if media_type not in ("movie", "series", "person"):
            continue

        seen_tmdb_ids.add(tmdb_id)

        if media_type == "person":
            enriched.append({
                "id": None,
                "tmdb_id": tmdb_id,
                "type": "person",
                "title": res.get("name"),
                "poster_path": tmdb.poster_url(res.get("profile_path")),
                "known_for_department": res.get("known_for_department"),
                "in_library": False,
            })
            continue

        local = local_map.get((tmdb_id, media_type))
        if local:
            item = media_presentation.format_media(local)
            item["type"] = media_type  # TMDB source of truth; local row may differ
            item["in_library"] = True
            if lang:
                # Library rows carry the default-language title; the search result
                # is already in the user's language (#417). A stored translation
                # still wins - it's overlaid below.
                item["title"] = res.get("title") or res.get("name") or item.get("title")
                item["overview"] = res.get("overview") or item.get("overview")
            # Fill in missing display fields from TMDB search result
            if not item.get("poster_path"):
                item["poster_path"] = tmdb.poster_url(res.get("poster_path"))
            if not item.get("release_date"):
                item["release_date"] = res.get("release_date") or res.get("first_air_date")
            if not item.get("title"):
                item["title"] = res.get("title") or res.get("name")
        else:
            item = {
                "id": None,
                "tmdb_id": tmdb_id,
                "type": media_type,
                "title": res.get("title") or res.get("name"),
                "original_title": res.get("original_title") or res.get("original_name"),
                "overview": res.get("overview"),
                "poster_path": tmdb.poster_url(res.get("poster_path")),
                "backdrop_path": tmdb.poster_url(res.get("backdrop_path"), size="w1280"),
                "release_date": res.get("release_date") or res.get("first_air_date"),
                "tmdb_rating": res.get("vote_average"),
                "in_library": False,
                "adult": res.get("adult", False),
            }
        enriched.append(item)

    # 4. On page 1, append local library items that TMDB didn't return
    if page == 1:
        fallback_q = (
            select(Media)
            .options(joinedload(Media.show))
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .where(Media.tmdb_id.notin_(seen_tmdb_ids))
            .limit(10)
        )
        if type:
            fallback_q = fallback_q.where(Media.media_type == type)
        else:
            fallback_q = fallback_q.where(Media.media_type != MediaType.episode)
        fallback_result = await db.execute(fallback_q)
        for m in fallback_result.scalars().all():
            item = media_presentation.format_media(m)
            item["in_library"] = True
            enriched.append(item)

    await media_presentation.enrich_with_state(db, effective_user_id, enriched)
    await _apply_search_translations(db, effective_user_id, enriched, lang)
    return {
        "page": page,
        "total_pages": total_pages,
        "total_results": total_results,
        "results": enriched,
    }

