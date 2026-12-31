# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

async def verify_image_token(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: Annotated[str | None, Query(description="AnyList API key")] = None,
    x_api_key: Annotated[str | None, Header(alias="X-Api-Key")] = None,
) -> int:
    token = None
    auth = request.headers.get("Authorization")
    if auth and auth.startswith("Bearer "):
        token = auth.split(" ")[1]
    else:
        token = request.query_params.get("token")
        if not token:
            cookie_str = request.headers.get("Cookie") or ""
            match = re.search(r"(?:^|;\s*)token=([^;]+)", cookie_str)
            if match:
                token = urllib.parse.unquote(match.group(1))

    user = await get_optional_user(db=db, token=token) if token else None
    authenticated = await get_current_user_or_api_key(
        db=db,
        jwt_user=user,
        api_key=api_key,
        x_api_key=x_api_key,
    )
    return authenticated.id

@router.get("/image/{size}/{path:path}")
async def serve_image(
    size: str,
    path: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: int = Depends(verify_image_token),
):
    if not path.startswith("/"):
        path = "/" + path

    from core.image_cache import (
        ALLOWED_SIZES,
        TVDB_SIZE,
        ARTWORK_ORIGINS,
        upstream_image_url,
        download_and_cache_image,
        prune_cache_bg,
    )
    try:upstream = upstream_image_url(size, path)
    except ValueError:raise HTTPException(400,'Invalid artwork path') from None

    # Check settings
    gs = await settings_store.get_global_settings(db)

    if not gs or not gs.image_cache_enabled:
        return RedirectResponse(upstream, headers={"Cache-Control": "public, max-age=86400"})

    if size != TVDB_SIZE and size not in ALLOWED_SIZES and size not in ARTWORK_ORIGINS:
        raise HTTPException(status_code=400, detail="Invalid image size")
    if ".." in path:
        raise HTTPException(status_code=400, detail="Invalid image path")

    local_path_str = await download_and_cache_image(db, size, path)
    if not local_path_str:
        return RedirectResponse(upstream, headers={"Cache-Control": "public, max-age=3600"})

    # Eviction pruning check in background
    bg_tasks = BackgroundTask(prune_cache_bg, limit_gb=gs.image_cache_limit_gb)

    return FileResponse(
        local_path_str,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
        background=bg_tasks,
    )

def _rpdb_client() -> httpx.AsyncClient:
    global _RPDB_CLIENT
    if _RPDB_CLIENT is None or _RPDB_CLIENT.is_closed:
        _RPDB_CLIENT = httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
    return _RPDB_CLIENT

async def close_rpdb_client() -> None:
    global _RPDB_CLIENT
    if _RPDB_CLIENT is not None and not _RPDB_CLIENT.is_closed:
        await _RPDB_CLIENT.aclose()
    _RPDB_CLIENT = None

@router.get("/rating-poster/{provider}/{rpdb_id}")
async def serve_rating_poster(
    provider: str,
    rpdb_id: str,
    fallback: str = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    user_id: int | None = Depends(verify_image_token),
):
    """RatingPosterDB rating-overlay poster for a movie/show portrait slot
    (#377). The API key stays server-side - Scrob fetches the RPDB image and
    streams it back, exactly like the TMDB proxy above. Any failure (no key,
    RPDB down, non-image response) falls back to the already-proxied TMDB
    poster the caller passed in `fallback`."""
    # Public provider fallbacks no longer need a second hop through this server.
    try:
        target=urllib.parse.urlsplit(fallback)
    except ValueError:
        raise HTTPException(status_code=400,detail='Invalid fallback') from None
    provider_fallback=(target.scheme=='https' and target.netloc in ('image.tmdb.org','artworks.thetvdb.com')
                       and not target.username and not target.password)
    legacy_fallback=fallback.startswith('/api/proxy/media/image/') and not target.netloc
    if not (provider_fallback or legacy_fallback) or any(ord(char)<32 for char in fallback) or '\\' in fallback:
        raise HTTPException(status_code=400, detail="Invalid fallback")

    def _to_fallback() -> RedirectResponse:
        return RedirectResponse(
            fallback, status_code=302,
            headers={"Cache-Control": "public, max-age=3600"},
        )

    if provider not in _RPDB_PROVIDERS or not _RPDB_ID_RE.match(rpdb_id):
        return _to_fallback()
    if user_id is None:
        return _to_fallback()

    settings_row = (await db.execute(
        select(UserSettings).where(UserSettings.user_id == user_id)
    )).scalar_one_or_none()

    from core.rpdb import normalize_api_key
    try:
        key = normalize_api_key(settings_row.rpdb_api_key) if settings_row else None
    except ValueError:
        key = None
    if not key:
        return _to_fallback()

    url = (
        f"https://api.ratingposterdb.com/{urllib.parse.quote(key, safe='')}"
        f"/{provider}/poster-default/{rpdb_id}.jpg?fallback=true"
    )
    try:
        resp = await _rpdb_client().get(url)
    except httpx.HTTPError:
        return _to_fallback()

    content_type = resp.headers.get("content-type", "")
    if resp.status_code != 200 or not content_type.startswith("image/"):
        return _to_fallback()

    return Response(
        content=resp.content,
        media_type=content_type or "image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )

