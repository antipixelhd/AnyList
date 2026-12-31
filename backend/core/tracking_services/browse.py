# ruff: noqa
from ._shared import *

async def browse_context(body: BrowseContextRequest, response: Response, db: AsyncSession = Depends(get_db, scope="function"),
                         viewer: User = Depends(get_current_user_or_api_key)):
    """Refresh only viewer-owned state for an already rendered browse selection."""
    response.headers['Cache-Control'] = 'private, no-store'
    await catalog_access(db, viewer)
    if not viewer or not body.items:
        return {'items': []}
    from core.tracking_editor import attach_editor_context
    rows = [{**item.model_dump(), 'id': None if item.tmdb_id else item.id}
            for item in body.items if item.id or item.tmdb_id]
    await attach_editor_context(db, viewer, rows)
    return {'items': rows}

async def contributor_directory(
    kind: Literal['staff', 'studio'],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    scope: Literal['all', 'screen', 'movie', 'series', 'game'] = 'all',
    sort: Literal['popular', 'birthdays', 'credits', 'name'] | None = None,
    page: Annotated[int, Query(ge=1, le=100)] = 1,
    day: Annotated[str | None, Query(pattern=r'^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$')] = None,
    job: StaffJob | None = None,
    preview: bool = False,
) -> dict:
    from core.contributor_browse import browse_contributors
    from core.game_access import allowed, require
    from core.game_content import hide_erotic_games

    await catalog_access(db, viewer)
    if scope == 'game':
        if viewer is None:
            raise HTTPException(401, 'Sign in to use Games')
        require(viewer)
    if kind == 'studio':
        sort = sort or 'credits'
        if sort not in ('credits', 'name'):
            raise HTTPException(422, 'Studio sorting supports catalogue credits or name')
    else:
        sort = sort or 'popular'
        if sort not in ('popular', 'birthdays'):
            raise HTTPException(422, 'Staff sorting supports person popularity or birthdays')
    screen = tuple(domain for domain in ('movie', 'series') if scope in ('all', 'screen', domain))
    games = ('game',) if scope in ('all', 'game') and allowed(viewer) else ()
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await browse_contributors(db, kind=kind, domains=screen + games, sort=sort, page=page, day=day,
            job=job if kind == 'staff' else None, preview=preview,
            show_anime=await anime_is_visible(db) if screen else True,
            hide_erotic=await hide_erotic_games(db, viewer.id) if games else True)
    except TimeoutError as exc:
        raise HTTPException(503, 'Contributor rankings are temporarily unavailable') from exc

async def browse_facets(response: Response, media_type: Literal['movie', 'series'] = 'movie', region: str | None = Query(None, pattern='^[A-Z]{2}$'), genres: Annotated[str, Query(max_length=200)] = '', db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    settings = await settings_store.screen_discovery_settings(db, viewer)
    require_catalog_access(viewer, settings.allow_guests)
    response.headers['Cache-Control'] = 'private, no-store'
    from core import browse_snapshot_cache as snapshots
    region = region or settings.country or 'US'
    services = await snapshots.provider_options(media_type, region, settings.tmdb_key)
    return {**await snapshots.facets(db, media_type, region, services, browse_genres(genres)),
            'cinema_country': settings.country}

def browse_genres(value: str) -> list[int | str]:
    parts = value.split(',') if value else []
    if len(parts) > 12:
        raise HTTPException(422, 'Choose up to 12 valid filters')
    result = []
    for part in parts:
        if not part:
            raise HTTPException(422, 'Choose up to 12 valid filters')
        if part.startswith('name:') and 0 < len(part[5:]) <= 80 and part[5:].strip() == part[5:] and not any(ord(c) < 32 for c in part):
            result.append(part)
        else:
            result.extend(browse_ids(part))
    return list(dict.fromkeys(result))

def browse_ids(value: str) -> list[int]:
    if not value:
        return []
    parts = value.split(',')
    if len(parts) > 12 or any(not p.isdecimal() or not 0 < int(p) < 2147483647 for p in parts):
        raise HTTPException(422, 'Choose up to 12 valid filters')
    return list(dict.fromkeys(map(int, parts)))

async def browse_sections(response: Response, media_type: Literal['movie', 'series'] = 'movie', region: str | None = Query(None, pattern='^[A-Z]{2}$'), min_score: Annotated[float, Query(ge=0, le=10)] = 0, unfiltered: Annotated[bool, Query()] = False, stream: Annotated[bool, Query()] = False, db: AsyncSession = Depends(get_db, scope="request"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.browse import browse_sections as sections
    from core import browse_snapshot_cache
    settings = await settings_store.screen_discovery_settings(db, viewer)
    require_catalog_access(viewer, settings.allow_guests)
    response.headers['Cache-Control'] = 'private, no-store'
    options = dict(media_type=media_type, region=region or settings.country or 'US',
                              show_anime=settings.show_anime, key=settings.tmdb_key, mdblist_key=settings.mdblist_key,
                              **browse_result_filters(settings.minimum_runtime, settings.excluded_categories,
                                                      surface='popular', unfiltered=unfiltered),
                              unfiltered=unfiltered, min_score=min_score)
    options['include_rereleases'] = settings.include_rereleases
    if stream:
        from core.fast_json import dumps_bytes
        async def updates():
            try:
                async for update in browse_snapshot_cache.stream(db, viewer, options):
                    yield dumps_bytes(update) + b'\n'
            except Exception:
                yield b'{"error":"Unable to load titles. Try again."}\n'
        return StreamingResponse(updates(), media_type='application/x-ndjson',
            headers={'Cache-Control': 'private, no-store', 'X-Accel-Buffering': 'no'})
    try:
        # Reuse the prepared public snapshot for non-streaming requests too
        # (including signed-in viewers via thin overlay) with singleflight coalescing.
        return await browse_snapshot_cache.load_or_build_sections(db, viewer, options, sections)
    except Exception:
        raise HTTPException(502, 'Unable to load titles. Try again.')

async def browse(response: Response, request: Request, q: str = Query('', max_length=200), media_type: Literal['movie', 'series'] = 'movie',
                 page: int = Query(1, ge=1, le=50000), genres: str = Query('', max_length=200),
                 start: date | None = None, end: date | None = None, status: Literal['', 'airing', 'returning', 'finished', 'cancelled', 'upcoming', 'released'] = '',
                 provider: int | None = Query(None, ge=1), region: str | None = Query(None, pattern='^[A-Z]{2}$'),
                 sort: Literal['trending', 'popular', 'score', 'newest', 'oldest', 'upcoming', 'title'] = 'popular', source: Literal['', 'local', 'remote'] = '',
                 min_score: Annotated[float, Query(ge=0, le=10)] = 0,
                 cinema: Annotated[bool, Query()] = False,
                 unfiltered: Annotated[bool, Query()] = False,
                 include_returning: Annotated[bool, Query(include_in_schema=False)] = True,
                 include_rereleases: Annotated[bool | None, Query()] = None,
                 timeline: Annotated[bool, Query()] = False,
                 with_facets: Annotated[bool, Query()] = False,
                 cursor: Annotated[str | None, Query(max_length=220)] = None,
                 window_target: Annotated[int | None, Query(ge=24, le=96)] = None,
                 preview: bool = False,
                 membership_revision: Annotated[str | None, Query(pattern=r'^[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}:[01]$')] = None,
                 db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.browse import browse_page, browse_window, MOVIE_GENRES, TV_GENRES
    from core.chronological_discovery import upcoming_request
    from core.browse_cursor import ExpiredSearchCursor, InvalidSearchCursor, decode_search_cursor
    try:
        positions=decode_search_cursor(cursor)
    except ExpiredSearchCursor:
        raise HTTPException(422,'Search cursor expired') from None
    except ValueError:
        raise HTTPException(422,'Invalid search cursor') from None
    settings = await settings_store.screen_discovery_settings(db, viewer, membership_revision=membership_revision)
    require_catalog_access(viewer, settings.allow_guests)
    response.headers['Cache-Control'] = 'private, no-store'
    if include_rereleases is None:
        include_rereleases = settings.include_rereleases
    country = region or settings.country
    region = country or 'US'
    genre_ids = browse_genres(genres)
    allowed = MOVIE_GENRES if media_type == 'movie' else TV_GENRES
    if not {value for value in genre_ids if isinstance(value, int)}.issubset(allowed) or (start and end and start > end):
        raise HTTPException(422, 'Check genres and release dates')
    if (media_type == 'movie' and status not in ('', 'released', 'upcoming')) or (media_type == 'series' and status == 'released'):
        raise HTTPException(422, 'Choose a status for this media type')
    upcoming = upcoming_request({'status': status, 'sort': sort})
    try:
        options = dict(term=q.strip(), media_type=media_type, page=page, source=source, cursor=positions, event_view=timeline,
            season_context_size=None,
            membership_current=settings.membership_current,
            show_anime=settings.show_anime, key=settings.tmdb_key, mdblist_key=settings.mdblist_key, genres=genre_ids,
            start=start.isoformat() if start else None, end=end.isoformat() if end else None,
            status=status, provider=provider, region=region, sort=sort,
            **browse_result_filters(settings.minimum_runtime, settings.excluded_categories,
                                    surface='upcoming' if upcoming else 'search' if q.strip() else sort,
                                    unfiltered=unfiltered),
            min_score=min_score, cinema=cinema and media_type=='movie', audience_curation=not unfiltered,
            include_returning=include_returning, include_rereleases=include_rereleases,
            cinema_country=country if cinema and media_type=='movie' else None)
        if preview:
            return await browse_page(db, viewer, **options, preview=True)
        if timeline or sort == 'newest':
            from core import browse_snapshot_cache as snapshots
            cache_key = snapshots.identity(options, timeline=True)
            if cache_key:
                from core.tracking_editor import attach_contributor_editor_context
                # Prepared category reads already contain the complete first page.
                bundle = await snapshots.read_saved(snapshots.identity(options)) if with_facets else None
                if bundle:
                    result = {**bundle['timeline'], 'facets': bundle['facets']}
                else:
                    result = await snapshots.read_saved(cache_key)
                    if result is None:
                        result = await browse_page(db, None, **options, attach_context=False)
                        await snapshots.save(cache_key, result)
                    if with_facets:
                        await db.commit()
                        services = await snapshots.provider_options(media_type, region, settings.tmdb_key)
                        result['facets'] = await snapshots.facets(db, media_type, region, services, genre_ids)
                await attach_contributor_editor_context(db, viewer, result['results'], include_background=True)
                return result
        if window_target is not None and options['term'] and page == 1 and not cursor:
            result = await browse_window(db, viewer, target=window_target, disconnected=request.is_disconnected, **options)
            return result if result is not None else Response(status_code=499)
        return await browse_page(db, viewer, **options)
    except InvalidSearchCursor as error:
        raise HTTPException(422, str(error)) from None
    except Exception:
        raise HTTPException(502, 'Unable to load more titles. Try again.')

async def catalog(q: str = "", media_type: Literal["movie", "series"] = "movie",
                  region: str | None = Query(None, pattern='^[A-Z]{2}$'),
                  unfiltered: Annotated[bool, Query()] = False,
                  broaden: Annotated[bool, Query()] = False,
                  scan_empty: Annotated[bool, Query()] = False,
                  db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.browse import browse_page
    await catalog_access(db, viewer)
    term = q.strip()[:200]
    key = await settings_store.get_user_tmdb_key(db, viewer.id if viewer else None)
    filters = dict(term=term, media_type=media_type, show_anime=await anime_is_visible(db), key=key,
        genres=[], start=None, end=None, status='', provider=None, region=region or 'US',
        sort='popular' if term else 'title', audience_curation=not unfiltered,
        **({'min_runtime': 0, 'excluded_genres': []} if unfiltered else await result_filters(db, viewer)),
        **screen_thresholds('search', unfiltered=unfiltered or broaden))
    result = await browse_page(db, viewer, page=1, source='' if term else 'local', **filters)
    if scan_empty and term:
        from core.browse_cursor import decode_search_cursor
        # Empty early provider pages are not proof of an empty curated search.
        # Match the bounded six-page selection used by curated title search.
        for _ in range(5):
            if result['results'] or not result['has_more'] or result.get('notice'):
                break
            result = await browse_page(db, viewer, page=result['page'] + 1, source=result['source'],
                                       cursor=decode_search_cursor(result.get('cursor')), **filters)
    return result

async def catalog_preview(
    media_type: Literal['movie', 'series'],
    tmdb_id: Annotated[int, Path(gt=0, le=2147483647)],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
):
    from httpx import HTTPStatusError
    from core import tmdb
    from core.browse import GENRES
    from core.screen_local_search import mirrored_title
    await catalog_access(db, viewer)
    key = await settings_store.get_user_tmdb_key(db, viewer.id if viewer else None)
    raw = await mirrored_title(db, media_type, tmdb_id, preview=True)
    if not key and raw is None:
        raise HTTPException(409, 'A TMDB key is required to load this title')
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        raw = raw or await (tmdb.get_movie_light if media_type == 'movie' else tmdb.get_show_light)(tmdb_id, api_key=key)
    except HTTPStatusError as error:
        if error.response.status_code == 404:
            raise HTTPException(404, 'This title is no longer available on TMDB.') from None
        raise HTTPException(502, 'Title metadata is temporarily unavailable') from None
    except Exception:
        raise HTTPException(502, 'Title metadata is temporarily unavailable') from None
    from core.catalog_search import title_ends_with_world_premiere
    if raw.get('id') != tmdb_id or raw.get('adult') or title_ends_with_world_premiere(raw) or (
        not await anime_is_visible(db) and tracking_projection.is_anime(
            type('Candidate', (), {'tmdb_data': raw})())
    ):
        raise HTTPException(404, 'Title not found')
    date = raw.get('release_date') or raw.get('first_air_date') or ''
    return {'id':None,'tmdb_id':tmdb_id,'type':media_type,'title':raw.get('title') or raw.get('name'),
            'overview':raw.get('overview'),'poster':raw.get('poster_path'),'backdrop':raw.get('backdrop_path'),
            'runtime':raw.get('runtime'),'release_date':date,'year':date[:4], 'tmdb_score':raw.get('vote_average'),
            'genres':[g.get('name') or GENRES.get(g.get('id'), '') for g in raw.get('genres') or []]}

async def import_catalog_title(media_type: Literal['movie','series'], tmdb_id: Annotated[int, Path(gt=0, le=2147483647)], db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from httpx import HTTPStatusError
    from core.catalog_search import media_is_world_premiere, title_ends_with_world_premiere
    from core.enrichment import create_media_safely, enrich_media
    from core.screen_local_search import mirrored_title
    await catalog_access(db, viewer)
    key = await settings_store.get_user_tmdb_key(db, viewer.id if viewer else None)
    media = (await db.execute(select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType(media_type)))).scalar_one_or_none()
    if media is not None and media_is_world_premiere(media):
        raise HTTPException(404, 'Title not found')
    if media is None:
        raw = await mirrored_title(db, media_type, tmdb_id)
        if raw is not None and title_ends_with_world_premiere(raw):
            raise HTTPException(404, 'Title not found')
        if raw is None and not key:
            raise HTTPException(409, 'A TMDB key is required to load this title')
        try:
            media, created = await create_media_safely(db, tmdb_id, MediaType(media_type), title='')
            if created:
                await enrich_media(media, api_key=key, raise_not_found=True, **({'mirrored_data': raw} if raw else {}))
            if not media.title:
                raise ValueError('No title returned')
            if media_is_world_premiere(media):
                await db.rollback()
                raise HTTPException(404, 'Title not found')
            await db.commit()
        except HTTPException:
            raise
        except HTTPStatusError as error:
            await db.rollback()
            if error.response.status_code == 404:
                raise HTTPException(404, 'This title is no longer available on TMDB.') from None
            raise HTTPException(502, 'Unable to load title metadata; try again later') from None
        except Exception:
            await db.rollback()
            raise HTTPException(502, 'Unable to load title metadata; try again later')
    # Optional credits use the detail page's background endpoint after redirect.
    return {'id':media.id}
