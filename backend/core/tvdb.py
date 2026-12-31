"""TVDB v4 API client.

Token-based auth: POST /login returns a 30-day Bearer token.
We cache the token in memory (module-level) and refresh it when it expires.

TheTVDB v4 has two credential types: a free *project* key (key only) and a
*subscriber-supported* key, which must be sent together with the account's
subscriber PIN on /login (see GitHub #322/#325). Callers that resolve a key
from settings register its PIN via ``set_subscriber_pin`` so every downstream
request for that key picks it up.
"""
import asyncio
from contextlib import asynccontextmanager
import copy
import hashlib
import time
from urllib.parse import parse_qs, urlsplit
import weakref

import httpx

from core.fast_json import loads as json_loads

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_RETRYABLE = (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError)
_MAX_RETRIES = 2
_MAX_INFLIGHT = 128

TVDB_BASE = "https://api4.thetvdb.com/v4"

TVDB_IMAGE_BASE = "https://artworks.thetvdb.com"

DEFAULT_CACHE_TTL = 1800  # 30 minutes - same rationale as core/tmdb.py's response cache

# In-memory token cache keyed by (api_key, pin) - a PIN change must force a
# fresh /login rather than reusing a token minted for the old credential.
_token_cache: dict[tuple[str, str | None], tuple[str, float]] = {}
_token_lock = asyncio.Lock()

# api_key -> subscriber PIN, populated by callers as they resolve credentials.
_subscriber_pins: dict[str, str] = {}


def set_subscriber_pin(api_key: str | None, pin: str | None) -> None:
    """Record (or clear) the subscriber PIN paired with an API key so
    _get_token can include it on /login. A blank PIN clears any stored one."""
    if not api_key:
        return
    if pin:
        _subscriber_pins[api_key] = pin
    else:
        _subscriber_pins.pop(api_key, None)


from core.tmdb import _TTLCache

_cache = _TTLCache(maxsize=2000, compressed_json=True, max_bytes=16 * 1024 * 1024, budget_name="tvdb_http")
_http_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()
_transports: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, "_Transport"] = weakref.WeakKeyDictionary()


class _Transport:
    def __init__(self) -> None:
        self.slots = asyncio.Semaphore(12)
        self.inflight: dict[tuple, list] = {}


def _transport() -> _Transport:
    loop = asyncio.get_running_loop()
    state = _transports.get(loop)
    if state is None:
        state = _Transport()
        _transports[loop] = state
    return state


@asynccontextmanager
async def _http_client():
    if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            yield client
        return
    loop = asyncio.get_running_loop()
    client = _http_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        _http_clients[loop] = client
    yield client


async def close() -> None:
    state = _transports.pop(asyncio.get_running_loop(), None)
    if state is not None:
        tasks = [entry[0] for entry in state.inflight.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for client in list(_http_clients.values()):
        if not client.is_closed:
            await client.aclose()
    _http_clients.clear()

# BCP 47 (metadata_language) → ISO 639-3 used by TVDB
_TVDB_LANG: dict[str, str] = {
    "en":    "eng",
    "fr":    "fra",
    "de":    "deu",
    "es":    "spa",
    "es-MX": "spa",
    "it":    "ita",
    "pt-BR": "por",
    "pt-PT": "por",
    "ja":    "jpn",
    "ko":    "kor",
    "zh-CN": "zho",
    "zh-TW": "zho",
    "hi":    "hin",
    "ar":    "ara",
    "ru":    "rus",
    "nl":    "nld",
    "pl":    "pol",
    "tr":    "tur",
    "sv":    "swe",
    "cs":    "ces",
    "hu":    "hun",
    "hr":    "hrv",
    "sr":    "srp",
}


def tvdb_language(metadata_language: str | None) -> str | None:
    """Convert a BCP 47 metadata_language code to the ISO 639-3 code TVDB expects.

    An unset preference defaults to English: the settings UI shows an empty
    metadata_language as "-- English (default) --", but TVDB's own default
    when no language is requested is the show's original/native language
    (e.g. Japanese for anime) — unlike TMDB, which implicitly defaults to
    en-US. Passing None straight through here would silently break that
    "default is English" promise for every TVDB-sourced call.
    """
    return _TVDB_LANG.get(metadata_language or "en")


def _image_url(path: str | None) -> str | None:
    if not path:
        return None
    if path.startswith("http"):
        return path
    return f"{TVDB_IMAGE_BASE}{path}"


async def _get_token(api_key: str, pin: str | None = None) -> str:
    """Return a valid TVDB Bearer token, refreshing if necessary.

    ``pin`` overrides the PIN registered via set_subscriber_pin (used by the
    settings "test key" path, which validates a key before it is stored)."""
    if pin is None:
        pin = _subscriber_pins.get(api_key)
    cache_key = (api_key, pin)
    async with _token_lock:
        cached = _token_cache.get(cache_key)
        if cached:
            token, expires_at = cached
            # Refresh 1 hour before expiry
            if time.time() < expires_at - 3600:
                return token

        body = {"apikey": api_key}
        if pin:
            body["pin"] = pin
        async with _http_client() as client:
            r = await client.post(
                f"{TVDB_BASE}/login",
                json=body,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        r.raise_for_status()
        content = getattr(r, "content", None)
        data = json_loads(content) if isinstance(content, (bytes, bytearray)) and content else r.json()

        payload = data.get("data") if isinstance(data, dict) else None
        token = payload.get("token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError("Invalid TVDB login response")
        # TVDB tokens last 30 days; cache for 29 days
        expires_at = time.time() + 29 * 86400
        _token_cache[cache_key] = (token, expires_at)
        return token


async def _fetch_once(path: str, api_key: str, params: dict | None) -> dict:
    token = await _get_token(api_key)
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            async with _http_client() as client:
                r = await client.get(
                    f"{TVDB_BASE}{path}",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    params=params or {},
                )
            if r.status_code == 429:
                from core.catalogue_providers import retry_after_seconds
                wait = retry_after_seconds(r.headers.get("Retry-After", ""), 2 ** (attempt + 1))
                last_exc = httpx.HTTPStatusError("429 Too Many Requests", request=r.request, response=r)
                if attempt >= _MAX_RETRIES or wait > 5:
                    raise last_exc
                await asyncio.sleep(wait)
                continue
            r.raise_for_status()
            content = getattr(r, "content", None)
            return json_loads(content) if isinstance(content, (bytes, bytearray)) and content else r.json()
        except _RETRYABLE as exc:
            last_exc = exc
            if attempt >= _MAX_RETRIES:
                raise
            await asyncio.sleep(0.5 * (2**attempt))
    raise last_exc  # pragma: no cover


async def _get(
    path: str,
    api_key: str,
    params: dict | None = None,
    cache_ttl: float | None = DEFAULT_CACHE_TTL,
) -> dict:
    """cache_ttl: seconds to cache the response for, keyed by (path, params) -
    api_key is auth-only and doesn't change TVDB's response content, so it's
    deliberately excluded from the cache key (same reasoning as core/tmdb.py's
    _get). Pass cache_ttl=None to bypass caching (e.g. a "Refresh Metadata"
    action, where returning a stale cached response would make it a no-op)."""
    cache_key = None
    if cache_ttl is not None:
        cache_key = (path, tuple(sorted((params or {}).items())))
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached

    state = _transport()
    if cache_key is None:
        async with state.slots:
            return await _fetch_once(path, api_key, params)

    pin = _subscriber_pins.get(api_key) or ""
    auth_hash = hashlib.sha256(f"{api_key}:{pin}".encode()).digest()
    flight_key = (cache_key, auth_hash, cache_ttl)
    entry = state.inflight.get(flight_key)
    if entry is None and len(state.inflight) >= _MAX_INFLIGHT:
        async with state.slots:
            cached = _cache.get(cache_key)
            if cached is not None:
                return cached
            data = await _fetch_once(path, api_key, params)
            _cache.set(cache_key, data, cache_ttl)
            return data
    if entry is None:
        async def load():
            async with state.slots:
                data = await _fetch_once(path, api_key, params)
                _cache.set(cache_key, data, cache_ttl)
                return data
        entry = [asyncio.create_task(load()), 0]
        state.inflight[flight_key] = entry
    entry[1] += 1
    try:
        return copy.deepcopy(await asyncio.shield(entry[0]))
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            state.inflight.pop(flight_key, None)
            if not entry[0].done():
                entry[0].cancel()
            entry[0].add_done_callback(lambda task: task.exception() if not task.cancelled() else None)


async def validate_api_key(api_key: str, pin: str | None = None) -> bool:
    if not api_key:
        return False
    try:
        await _get_token(api_key, pin=pin)
        return True
    except Exception:
        return False


async def search_series(query: str, api_key: str, cache_ttl: float | None = DEFAULT_CACHE_TTL,
                        *, strict: bool = False) -> list[dict]:
    """Search for TV series by title. Returns list of simplified series dicts."""
    data = await _get("/search", api_key, params={"query": query, "type": "series"}, cache_ttl=cache_ttl)
    if strict and (not isinstance(data.get("data"), list) or data.get("status", "success") != "success"):
        raise ValueError("Invalid TVDB series search response")
    results = []
    for item in data.get("data") or []:
        tvdb_id_str = item.get("tvdb_id") or item.get("id") or ""
        try:
            tvdb_id = int(str(tvdb_id_str).lstrip("series-"))
        except (ValueError, TypeError):
            if strict:
                raise ValueError("Invalid TVDB search candidate") from None
            continue
        # The search endpoint's own "year" is sometimes blank even though it
        # returns a first_air_time - fall back to that so results still sort
        # out remakes/reboots that share a title (e.g. Ranma 1/2) instead of
        # showing up identical and unpickable (#364).
        year = item.get("year") or (item.get("first_air_time") or "")[:4] or None
        results.append({
            "tvdb_id": tvdb_id,
            "title": item.get("name") or item.get("translations", {}).get("eng", ""),
            "overview": item.get("overview") or item.get("overviews", {}).get("eng"),
            "year": year,
            "image_url": _image_url(item.get("image_url") or item.get("thumbnail")),
            "status": item.get("status"),
            "network": item.get("network"),
        })
    return results


async def get_series(tvdb_id: int, api_key: str, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    """Fetch series extended info including episodes for accurate per-season counts."""
    data = await _get(
        f"/series/{tvdb_id}/extended", api_key, params={"meta": "translations,episodes"}, cache_ttl=cache_ttl,
    )
    return data.get("data") or {}


async def get_series_airtime(tvdb_id: int, api_key: str) -> dict:
    """Read the extended schedule without asking TVDB for its complete episode list."""
    path = f"/series/{tvdb_id}/extended"
    data = _cache.get((path, (("meta", "translations,episodes"),)))
    if data is None:
        data = await _get(path, api_key)
    return data.get("data") or {}


async def get_person(person_id: int, api_key: str) -> dict:
    data = await _get(f"/people/{person_id}/extended", api_key)
    return data.get("data") or {}


async def get_movie(movie_id: int, api_key: str) -> dict:
    data = await _get(f"/movies/{movie_id}/extended", api_key)
    return data.get("data") or {}


async def get_company(company_id: int, api_key: str) -> dict:
    data = await _get(f"/companies/{company_id}", api_key)
    return data.get('data') or {}


async def find_movie(imdb_id: str, api_key: str) -> int | None:
    import re
    if not re.fullmatch(r"tt[0-9]+", imdb_id or ""):
        return None
    data = await _get(f"/search/remoteid/{imdb_id}", api_key)
    ids = {row["movie"]["id"] for row in data.get("data") or [] if row.get("movie") and row["movie"].get("id")}
    return next(iter(ids)) if len(ids) == 1 else None


async def search_movies(query: str, api_key: str) -> list[dict]:
    data = await _get("/search", api_key, params={"query": query, "type": "movie"})
    rows = []
    for item in data.get("data") or []:
        identifier = str(item.get("tvdb_id") or item.get("id") or "").removeprefix("movie-")
        if identifier.isdecimal():
            rows.append({"tvdb_id": int(identifier), "title": item.get("name"), "image_url": _image_url(item.get("image_url") or item.get("thumbnail"))})
    return rows


async def get_season(season_id: int, api_key: str, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    """Fetch extended season metadata, including translated names and overviews."""
    data = await _get(
        f"/seasons/{season_id}/extended",
        api_key,
        params={"meta": "translations"},
        cache_ttl=cache_ttl,
    )
    return data.get("data") or {}


def format_season(raw: dict, language: str | None = None) -> dict:
    """Normalise extended TVDB season metadata."""
    translations = raw.get("translations") or {}

    def _pick(key: str, field: str) -> str | None:
        entries = translations.get(key) or []
        fallback = None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if language and entry.get("language") == language:
                return entry.get(field) or None
            if entry.get("language") == "eng":
                fallback = entry.get(field) or None
        return fallback

    return {
        "season_number": raw.get("number"),
        "name": _pick("nameTranslations", "name") or raw.get("name"),
        "overview": _pick("overviewTranslations", "overview") or raw.get("overview"),
        "poster_path": _image_url(raw.get("image")),
        "air_date": raw.get("premiereDate"),
        "id": raw.get("id"),
    }


async def get_series_episodes(
    tvdb_id: int,
    season_number: int | None,
    api_key: str,
    language: str | None = None,
    cache_ttl: float | None = DEFAULT_CACHE_TTL,
    season_type: str = "official",
    *,
    complete: bool = False,
) -> list[dict]:
    """Fetch episodes for a specific season in the given season type
    ("official" = aired order; also "dvd", "absolute", "alternate", "regional",
    or a numbered custom/streaming type id - see #174), or every episode in the
    series in that type if season_number is None. Each episode's `seasonNumber`
    and `number` are that type's values.

    TVDB v4 has no `language` query param on this endpoint — it's silently
    ignored if passed. Translated episode name/overview require the separate
    `.../episodes/{season-type}/{lang}` path variant instead — and that variant
    silently ignores the `season` query param too, always returning the show's
    entire episode list regardless of what season was requested. So when a
    specific season_number is given, the filter is re-applied client-side
    below, unconditionally, rather than trusting the server to have honored it.
    """
    episodes = []
    page = 0
    path = f"/series/{tvdb_id}/episodes/{season_type}/{language}" if language else f"/series/{tvdb_id}/episodes/{season_type}"
    while True:
        params: dict = {"page": page}
        if season_number is not None:
            params["season"] = season_number
        data = await _get(
            path,
            api_key,
            params=params,
            cache_ttl=cache_ttl,
        )
        batch = (data.get("data") or {}).get("episodes")
        if complete:
            if not isinstance(batch, list) or not isinstance(data.get('links'), dict):
                raise ValueError('TVDB did not return a complete episode page')
            episodes.extend(batch)
            next_page = linked_page(data['links'].get('next'), path, page)
            if next_page is None:
                total = data['links'].get('total_items')
                if type(total) is not int or len(episodes) != total:
                    raise ValueError('TVDB returned an incomplete episode catalogue')
                break
            if not batch:
                raise ValueError('TVDB returned an empty intermediate episode page')
            page = next_page
            continue
        if not batch:
            break
        episodes.extend(batch)
        # TVDB paginates at 500; if we got fewer, we're done
        if len(batch) < 500:
            break
        page += 1
    if season_number is None:
        return episodes
    return [e for e in episodes if e.get("seasonNumber") == season_number]


def linked_page(link, path, current):
    if not link:
        return None
    parsed = urlsplit(link)
    base = urlsplit(TVDB_BASE)
    if parsed.netloc not in ('', base.netloc) or parsed.path not in ('', path, base.path + path):
        raise ValueError('TVDB returned an unexpected paging link')
    page, = parse_qs(parsed.query).get('page', [])
    number = int(page)
    if number != current + 1:
        raise ValueError('TVDB returned a nonconsecutive paging link')
    return number


async def get_episode_update(episode_id, api_key):
    result = await _get(f'/episodes/{episode_id}', api_key, cache_ttl=None)
    return result.get('data')


async def episode_update_page(api_key, since, page):
    result = await _get('/updates', api_key, {'type': 'episodes', 'since': since, 'page': page}, cache_ttl=None)
    updates, links = result.get('data'), result.get('links')
    if not isinstance(updates, list) or not isinstance(links, dict):
        raise ValueError('TVDB did not return a complete episode update page')
    return updates, linked_page(links.get('next'), '/updates', page), links.get('total_items')


def _series_translation(raw: dict, key: str, field: str, language: str | None) -> str | None:
    result = None
    for translation in (raw.get('translations') or {}).get(key) or []:
        if not isinstance(translation, dict):
            continue
        if language and translation.get('language') == language:
            return translation.get(field) or None
        if translation.get('language') == 'eng':
            result = translation.get(field) or None
    return result


def _series_remote_ids(raw: dict) -> tuple[str | None, int | None]:
    imdb_id = None
    tmdb_id = None
    for remote in raw.get('remoteIds') or []:
        source = (remote.get('sourceName') or '').upper()
        if source == 'IMDB' and not imdb_id:
            imdb_id = remote.get('id')
        elif 'MOVIEDB' in source and not tmdb_id:
            try:
                tmdb_id = int(remote.get('id'))
            except (TypeError, ValueError):
                pass
    return imdb_id, tmdb_id


def format_series_redirect(raw: dict, language: str | None) -> dict[str, str | int | None]:
    _, tmdb_id = _series_remote_ids(raw)
    return {'title': _series_translation(raw, 'nameTranslations', 'name', language) or raw.get('name'),
            'tmdb_id_cross': tmdb_id}


def format_series(raw: dict, language: str | None = None) -> dict:
    """Normalise TVDB extended series data into a frontend-friendly dict."""
    from core.countries import country_codes

    image = raw.get("image") or ""
    poster = _image_url(image) if image else None
    translated_title = _series_translation(raw, 'nameTranslations', 'name', language)
    eng_overview = _series_translation(raw, 'overviewTranslations', 'overview', language)

    genres = [g.get("name") for g in (raw.get("genres") or []) if g.get("name")]

    # Count episodes per season and derive premiere dates from embedded episodes
    episode_counts: dict[int, int] = {}
    season_premiere_dates: dict[int, str] = {}
    for ep in raw.get("episodes") or []:
        sn = ep.get("seasonNumber")
        if sn is None:
            continue
        episode_counts[sn] = episode_counts.get(sn, 0) + 1
        if ep.get("number") == 1 and ep.get("aired") and sn not in season_premiere_dates:
            season_premiere_dates[sn] = ep["aired"]

    seasons = []
    for s in raw.get("seasons") or []:
        if s.get("type", {}).get("type") == "official":
            sn = s.get("number")
            count = episode_counts.get(sn) if sn in episode_counts else (s.get("episodeCount") or 0)
            seasons.append({
                "season_number": sn,
                "name": s.get("name") or f"Season {sn}",
                "overview": None,
                "poster_path": _image_url(s.get("image")),
                "episode_count": count,
                "air_date": s.get("premiereDate") or season_premiere_dates.get(sn) or (str(s['year']) if s.get('year') else None),
                "year": s.get("year"),
                "id": s.get("id"),
            })
    seasons.sort(key=lambda x: x["season_number"] or 0)

    network = None
    for n in raw.get("networks") or []:
        if n.get("primaryLanguage") == "eng" or not network:
            network = n.get("name")

    age_rating = None
    for cr in raw.get("contentRatings") or []:
        if cr.get("country") == "usa" and cr.get("contentType") == "TV":
            age_rating = cr.get("name")
            break
    if not age_rating:
        for cr in raw.get("contentRatings") or []:
            age_rating = cr.get("name")
            break

    imdb_id, tmdb_id_cross = _series_remote_ids(raw)

    return {
        "tvdb_id": raw.get("id"),
        "title": translated_title or raw.get("name"),
        "original_title": raw.get("originalName") or raw.get("name"),
        "overview": eng_overview or raw.get("overview"),
        "poster_path": poster,
        "backdrop_path": _image_url(raw.get("artworks", [{}])[0].get("image") if raw.get("artworks") else None),
        "first_air_date": raw.get("firstAired"),
        "last_air_date": raw.get("lastAired"),
        "status": (raw.get("status") or {}).get("name"),
        "genres": genres,
        "network": network,
        "seasons": seasons,
        "original_language": raw.get("originalLanguage"),
        "origin_country": country_codes(raw.get("originalCountry")),
        "age_rating": age_rating,
        "imdb_id": imdb_id,
        "tmdb_id_cross": tmdb_id_cross,
    }


def format_cast(raw: dict) -> list[dict]:
    """Extract actor list from TVDB extended series data."""
    characters = [c for c in (raw.get("characters") or []) if c.get("type") == 3]
    characters.sort(key=lambda x: x.get("sort") or 999)
    return [
        {
            "tmdb_id": None,
            "person_id": c.get("peopleId") or c.get("personId"),
            "name": c.get("personName") or "",
            "character": c.get("name") or "",
            "profile_path": _image_url(c.get("personImgURL") or c.get("image")),
        }
        for c in characters[:12]
        if c.get("personName")
    ]


def format_episode(raw: dict) -> dict:
    return {
        "tvdb_id": raw.get("id"),
        "season_number": raw.get("seasonNumber"),
        "episode_number": raw.get("number"),
        "name": raw.get("name"),
        "overview": raw.get("overview"),
        "air_date": raw.get("aired"),
        "runtime": raw.get("runtime"),
        "image_url": _image_url(raw.get("image")),
    }
