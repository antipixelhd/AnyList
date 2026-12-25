import asyncio
from collections import OrderedDict
import copy
import hashlib
import time
import weakref
from contextlib import contextmanager
import httpx
from core.config import settings
from core.fast_json import compress_bytes, decompress_bytes, dumps_bytes, loads as json_loads

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"

# Errors that are worth retrying (transient). 404/4xx are permanent — don't retry.
_RETRYABLE = (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError)

DEFAULT_CACHE_TTL = 1800  # 30 minutes — TMDB metadata/discovery results don't need to be fresher than this

# Request-path budget. Kept deliberately tight: these calls sit inside
# page-render fan-outs (home page enrich_with_state, Next Up, etc.), so a wide
# retry window turns "TMDB is unreachable" into a multi-minute hang and a proxy
# 504 instead of a quick fall-back to locally-stored data. The circuit breaker
# below then makes every call after the first failure return instantly.
_HTTP_TIMEOUT = 8.0
_MAX_RETRIES = 1
_BACKOFF_BASE = 1  # seconds; sleep is _BACKOFF_BASE * 2**attempt between tries

# Circuit breaker: after _BREAKER_THRESHOLD consecutive retryable failures,
# short-circuit every _get for _BREAKER_COOLDOWN seconds. _fail_count is not
# reset when the cooldown lapses, so the first probe request that fails again
# re-opens the breaker immediately; a single success resets everything.
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN = 45.0
_breaker_fail_count = 0
_breaker_open_until = 0.0


class TMDBUnavailable(Exception):
    """Raised by _get while the circuit breaker is open (TMDB looks down).
    Callers that already tolerate a missing TMDB response - the metadata
    enrichers, trending rows, etc. - catch this like any other fetch error."""


def _breaker_blocked() -> bool:
    return _breaker_open_until > time.monotonic()


def _breaker_record_success() -> None:
    global _breaker_fail_count, _breaker_open_until
    _breaker_fail_count = 0
    _breaker_open_until = 0.0


def _breaker_record_failure() -> None:
    global _breaker_fail_count, _breaker_open_until
    _breaker_fail_count += 1
    if _breaker_fail_count >= _BREAKER_THRESHOLD:
        _breaker_open_until = time.monotonic() + _BREAKER_COOLDOWN


class _TTLCache:
    """Bounded LRU in-process cache with optional compressed-JSON storage.

    When ``compressed_json=True`` (for pure JSON API/snapshot dicts), values are
    stored as zstd-compressed UTF-8 JSON bytes via ``pydantic_core``/``orjson``
    instead of live Python object graphs. That eliminates ``copy.deepcopy`` on
    every hit (~10x faster reads), slashes RSS by ~15-20x, and enforces
    soft/hard byte caps coordinated with ``core.ram_budget.budget_manager`` when
    registered.
    """

    _COMPRESS_THRESHOLD = 512

    def __init__(
        self,
        maxsize: int = 2000,
        *,
        compressed_json: bool = False,
        max_bytes: int | None = None,
        budget_name: str | None = None,
    ):
        # entry tuple: (expires_at, stored, stored_bytes, raw_bytes, compressed)
        self._store: OrderedDict[tuple, tuple[float, object, int, int, bool]] = OrderedDict()
        self._maxsize = maxsize
        self._compressed_json = compressed_json
        self._soft_max_bytes = max_bytes
        self._max_bytes = max_bytes
        self._enabled = maxsize > 0
        self._budget_name = budget_name
        self._manager = None
        self._total_bytes = 0
        self._total_raw_bytes = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._writes = 0
        if budget_name is not None:
            from core.ram_budget import budget_manager
            budget_manager.register(budget_name, self)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def __len__(self) -> int:
        return len(self._store)

    def apply_allocation(self, alloc, *, manager=None) -> None:
        self._manager = manager
        self._enabled = bool(alloc.enabled and alloc.maxsize > 0)
        self._maxsize = alloc.maxsize
        if self._compressed_json:
            self._soft_max_bytes = alloc.soft_max_bytes
            self._max_bytes = alloc.hard_max_bytes
        else:
            self._soft_max_bytes = None
            self._max_bytes = None
        if not self._enabled:
            self.clear()
            return
        while len(self._store) > self._maxsize or (
            self._max_bytes is not None
            and self._store
            and self._total_bytes > self._max_bytes
        ):
            oldest_key = next(iter(self._store))
            self._evict(oldest_key, count_eviction=True)

    def _evict(self, key: tuple, *, count_eviction: bool = False) -> None:
        old = self._store.pop(key, None)
        if old is not None:
            self._total_bytes -= old[2]
            self._total_raw_bytes -= old[3]
            if count_eviction:
                self._evictions += 1

    def _sweep_expired(self, now: float) -> None:
        expired = [k for k, entry in self._store.items() if now >= entry[0]]
        for k in expired:
            self._evict(k)

    def delete(self, key: tuple) -> bool:
        if key in self._store:
            self._evict(key)
            return True
        return False

    def get(self, key: tuple):
        if not self._enabled:
            return None
        entry = self._store.get(key)
        if entry is None:
            self._misses += 1
            return None
        expires_at, stored, _size, _raw_size, compressed = entry
        if time.monotonic() >= expires_at:
            self._evict(key)
            self._misses += 1
            return None
        self._hits += 1
        self._store.move_to_end(key)
        if self._compressed_json:
            raw = decompress_bytes(stored) if compressed else stored
            return json_loads(raw)
        return copy.deepcopy(stored)

    def set(self, key: tuple, value, ttl: float) -> None:
        if not self._enabled or self._maxsize <= 0:
            return
        now = time.monotonic()
        self._writes += 1
        if self._writes >= 64:
            self._writes = 0
            self._sweep_expired(now)
        if self._compressed_json:
            raw = dumps_bytes(value)
            raw_size = len(raw)
            if raw_size >= self._COMPRESS_THRESHOLD:
                stored = compress_bytes(raw, level=1)
                compressed = True
            else:
                stored = raw
                compressed = False
            size = len(stored)
            if self._max_bytes is not None and size > self._max_bytes:
                return
        else:
            stored = copy.deepcopy(value)
            compressed = False
            size = 0
            raw_size = 0
        if key in self._store:
            self._evict(key)
        while len(self._store) >= self._maxsize or (
            self._max_bytes is not None
            and self._store
            and self._total_bytes + size > self._max_bytes
        ):
            oldest_key = next(iter(self._store))
            self._evict(oldest_key, count_eviction=True)
        self._store[key] = (now + ttl, stored, size, raw_size, compressed)
        self._total_bytes += size
        self._total_raw_bytes += raw_size
        if (
            self._manager is not None
            and self._soft_max_bytes
            and self._total_bytes >= int(self._soft_max_bytes * self._manager.warn_ratio)
        ):
            self._manager.observe_usage(
                self._budget_name, self._total_bytes, self._soft_max_bytes, self._max_bytes
            )

    def clear(self) -> None:
        self._store.clear()
        self._total_bytes = 0
        self._total_raw_bytes = 0

    def stats(self) -> dict:
        return {
            "entries": len(self._store),
            "bytes": self._total_bytes,
            "raw_bytes": self._total_raw_bytes,
            "hits": self._hits,
            "misses": self._misses,
            "evictions": self._evictions,
        }


_cache = _TTLCache(maxsize=2000, compressed_json=True, max_bytes=24 * 1024 * 1024, budget_name="tmdb_http")


def _cached_response(url, params):
    """Compose cached title parts without extending any component's expiry."""
    params = params or {}
    exact = _cache.get((url, tuple(sorted(params.items()))))
    if exact is not None:
        return exact
    appended = params.get('append_to_response')
    if not appended:
        return None
    parts = url.removeprefix(TMDB_BASE + '/').split('/')
    if len(parts) != 2 or parts[0] not in ('movie', 'tv') or not parts[1].isdigit():
        return None
    base_params = tuple(sorted((key, value) for key, value in params.items() if key != 'append_to_response'))
    base = _cache.get((url, base_params))
    if base is None:
        return None
    for name in appended.split(','):
        value = _cache.get((url + '/' + name, base_params))
        if value is None:
            return None
        base[name] = value
    return base

def _cache_response(url, params, data, ttl):
    """Share base title and appended evidence without mixing language variants."""
    _cache.set((url, tuple(sorted((params or {}).items()))), data, ttl)
    relative = url.removeprefix(TMDB_BASE + '/')
    parts = relative.split('/')
    if len(parts) != 2 or parts[0] not in ('movie', 'tv') or not parts[1].isdigit():
        return
    appended = (params or {}).get('append_to_response')
    if not appended:
        return
    base_params = {key: value for key, value in params.items() if key != 'append_to_response'}
    names = appended.split(',')
    base = {key: value for key, value in data.items() if key not in names}
    _cache.set((url, tuple(sorted(base_params.items()))), base, ttl)
    for name in names:
        payload = data.get(name)
        if isinstance(payload, dict):
            _cache.set((url + '/' + name, tuple(sorted(base_params.items()))), payload, ttl)


# Each event loop owns its connections and cancellation state. Public payloads
# are shared, but callers always receive independent mutable dictionaries.
_transports = weakref.WeakKeyDictionary()
_foreground = weakref.WeakKeyDictionary()
_MAX_INFLIGHT = 128


class _Transport:
    def __init__(self):
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(_HTTP_TIMEOUT),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8))
        self.slots = asyncio.Semaphore(16)
        self.inflight = {}


def _transport():
    loop = asyncio.get_running_loop()
    if loop not in _transports:
        _transports[loop] = _Transport()
    return _transports[loop]


def foreground_pending():
    return asyncio.get_running_loop() in _foreground


async def wait_for_foreground():
    loop = asyncio.get_running_loop()
    while activity := _foreground.get(loop):
        await activity[0].wait()


@contextmanager
def foreground_read():
    """Count direct TMDB reads and screen requests proxied to API readers."""
    loop = asyncio.get_running_loop()
    activity = _foreground.get(loop)
    if activity is None:
        activity = _foreground[loop] = [asyncio.Event(), 0]
    activity[1] += 1
    try:
        yield
    finally:
        activity[1] -= 1
        if not activity[1]:
            del _foreground[loop]
            activity[0].set()


async def close():
    """Close this application's pooled connections after background jobs stop."""
    state = _transports.pop(asyncio.get_running_loop(), None)
    if state is not None:
        tasks = [entry[0] for entry in state.inflight.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await state.client.aclose()


def get_headers(api_key: str = None) -> dict:
    key = api_key or getattr(settings, 'tmdb_api_key', None)
    if not key:
        return {}
    return {
        "Authorization": f"Bearer {key}",
        "accept": "application/json",
    }


async def _get(
    url: str,
    *,
    headers: dict = None,
    params: dict = None,
    max_retries: int = _MAX_RETRIES,
    cache_ttl: float | None = DEFAULT_CACHE_TTL,
) -> dict:
    """Shared GET helper with retry + exponential backoff for transient failures.

    cache_ttl: seconds to cache the response for, keyed by (url, params) — the
    api_key in `headers` is auth-only and doesn't change TMDB's response content,
    so it's deliberately excluded from the cache key to share hits across users/
    jobs. Pass cache_ttl=None to bypass caching (e.g. validate_api_key, where the
    response genuinely depends on which key was used).

    Raises TMDBUnavailable immediately (no HTTP attempt) while the circuit
    breaker is open — see the _breaker_* helpers above.
    """
    cache_key = None
    if cache_ttl is not None:
        cache_key = (url, tuple(sorted((params or {}).items())))
        cached = _cached_response(url, params)
        if cached is not None:
            return cached

    if _breaker_blocked():
        raise TMDBUnavailable("TMDB circuit breaker open")

    state = _transport()
    from core.game_work import Priority, current
    if current.get().priority != Priority.DIRECT:
        return await _load_uncached(state, url, headers, params, max_retries, cache_ttl, cache_key)
    with foreground_read():
        return await _load_uncached(state, url, headers, params, max_retries, cache_ttl, cache_key)


async def _load_uncached(state, url, headers, params, max_retries, cache_ttl, cache_key):
    if cache_key is None:
        # Authentication validation and forced refreshes must neither share an
        # in-flight task nor populate the public response cache.
        async with state.slots:
            return await _request(state.client, url, headers, params, max_retries)
    # Do not let a failed/invalid credential poison a concurrent caller's
    # request. Only completed public metadata is credential-independent.
    auth = hashlib.sha256(str(sorted((headers or {}).items())).encode()).digest()
    flight_key = (cache_key, auth, max_retries, cache_ttl)
    entry = state.inflight.get(flight_key)
    if entry is None and len(state.inflight) >= _MAX_INFLIGHT:
        # Bound retained tasks even during a burst of unique searches.
        async with state.slots:
            cached = _cached_response(url, params)
            if cached is not None:
                return cached
            data = await _request(state.client, url, headers, params, max_retries)
            _cache_response(url, params, data, cache_ttl)
            return data
    if entry is None:
        async def load():
            async with state.slots:
                data = await _request(state.client, url, headers, params, max_retries)
                _cache_response(url, params, data, cache_ttl)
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
            # Observe failures even when every awaiting caller was cancelled.
            entry[0].add_done_callback(lambda task: task.exception() if not task.cancelled() else None)


async def _request(client, url, headers, params, max_retries):
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            r = await client.get(url, headers=headers or {}, params=params)
            if r.status_code == 429:
                from core.catalogue_providers import retry_after_seconds
                wait = retry_after_seconds(r.headers.get("Retry-After", ''), 2 ** (attempt + 1))
                last_exc = httpx.HTTPStatusError(
                    "429 Too Many Requests", request=r.request, response=r
                )
                if wait > 5:
                    raise last_exc
                await asyncio.sleep(wait)
                continue
            r.raise_for_status()
            content = getattr(r, "content", None)
            data = json_loads(content) if isinstance(content, (bytes, bytearray)) and content else r.json()
            _breaker_record_success()
            return data
        except _RETRYABLE as e:
            last_exc = e
            if attempt < max_retries:
                await asyncio.sleep(_BACKOFF_BASE * 2 ** attempt)  # 1s, 2s, ...
        except httpx.HTTPStatusError:
            raise  # 4xx/5xx — don't retry, surface immediately
    # Only a genuine connectivity/timeout failure trips the breaker; a 429 just
    # means TMDB is up and throttling us.
    if isinstance(last_exc, _RETRYABLE):
        _breaker_record_failure()
    raise last_exc


async def validate_api_key(api_key: str) -> bool:
    if not api_key:
        return False
    try:
        await _get(f"{TMDB_BASE}/authentication", headers=get_headers(api_key), cache_ttl=None)
        return True
    except Exception:
        return False


async def get_movie(tmdb_id: int, api_key: str = None, language: str | None = None,
                    cache_ttl: float | None = DEFAULT_CACHE_TTL, *, load_local=None) -> dict:
    params: dict = {
        "append_to_response": "credits,release_dates,recommendations,external_ids,keywords,watch/providers",
    }
    if language:
        params["language"] = language
    url = f"{TMDB_BASE}/movie/{tmdb_id}"
    if load_local is not None and cache_ttl is not None and not language:
        cached = _cached_response(url, params)
        if cached is not None:
            return cached
        local = await load_local(tmdb_id, tuple(params["append_to_response"].split(",")), cache_ttl)
        if local is not None:
            data, remaining = local
            _cache_response(url, params, data, remaining)
            return data
    return await _get(
        url,
        headers=get_headers(api_key),
        params=params,
        cache_ttl=cache_ttl,
    )


def extract_credits_stingers(data: dict) -> tuple[bool, bool]:
    """Returns (has_mid_credits_scene, has_post_credits_scene) from a movie
    response's appended keywords (#319) - TMDB tags these via community-added
    keywords rather than a dedicated field, and only does so for movies."""
    names = {k.get("name", "") for k in (data.get("keywords") or {}).get("keywords", [])}
    return "duringcreditsstinger" in names, "aftercreditsstinger" in names


async def get_show(tmdb_id: int, api_key: str = None, language: str | None = None, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    params: dict = {
        "append_to_response": "credits,content_ratings,recommendations,external_ids,keywords,watch/providers",
    }
    if language:
        params["language"] = language
    data = await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}",
        headers=get_headers(api_key),
        params=params,
        cache_ttl=cache_ttl,
    )
    return data


async def get_season(tmdb_id: int, season_number: int, api_key: str = None, language: str | None = None, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    params: dict = {}
    if language:
        params["language"] = language
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/season/{season_number}",
        headers=get_headers(api_key),
        params=params or None,
        cache_ttl=cache_ttl,
    )


async def get_episode(tmdb_id: int, season_number: int, episode_number: int, api_key: str = None, language: str | None = None, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    # external_ids rides along so enrichment can persist the TVDB episode id
    # (and IMDb id) on the Media row without a second per-episode call.
    params: dict = {"append_to_response": "credits,external_ids"}
    if language:
        params["language"] = language
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/season/{season_number}/episode/{episode_number}",
        headers=get_headers(api_key),
        params=params,
        cache_ttl=cache_ttl,
    )


async def get_episode_external_ids(
    tmdb_id: int,
    season_number: int,
    episode_number: int,
    api_key: str = None,
) -> dict:
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/season/{season_number}/episode/{episode_number}/external_ids",
        headers=get_headers(api_key),
    )


# TMDB episode-group type ids -> a human label (see #174). 1 is the show's
# regular aired order and is offered separately, so it's excluded by callers.
EPISODE_GROUP_TYPE_LABELS = {
    1: "Original Air Date",
    2: "Absolute Order",
    3: "DVD Order",
    4: "Digital Order",
    5: "Story Arc",
    6: "Production Order",
    7: "TV Order",
}


async def get_episode_groups(
    tmdb_id: int, api_key: str = None, cache_ttl: float | None = DEFAULT_CACHE_TTL
) -> dict:
    """`GET /tv/{id}/episode_groups` - the alternate orderings TMDB has for a
    show. Returns `{"results": [{id, name, type, episode_count, group_count, ...}]}`."""
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/episode_groups",
        headers=get_headers(api_key),
        cache_ttl=cache_ttl,
    )


async def get_episode_group(
    group_id: str, api_key: str = None, cache_ttl: float | None = DEFAULT_CACHE_TTL
) -> dict:
    """`GET /tv/episode_group/{id}` - one ordering's full structure:
    `{id, name, type, groups: [{order, name, episodes: [{id, season_number,
    episode_number, order, ...}]}]}`. Each episode's season_number/episode_number
    are the canonical TMDB values; `order` is its 0-based slot in the group."""
    return await _get(
        f"{TMDB_BASE}/tv/episode_group/{group_id}",
        headers=get_headers(api_key),
        cache_ttl=cache_ttl,
    )


async def get_trending_movies(time_window: str = "day", page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/trending/movie/{time_window}", headers=get_headers(api_key), params=params)


async def get_trending_shows(time_window: str = "day", page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/trending/tv/{time_window}", headers=get_headers(api_key), params=params)


async def get_show_aggregate_credits(tmdb_id: int, api_key: str = None) -> dict:
    """All provider aggregate performances/jobs, without a cast truncation."""
    return await _get(f"{TMDB_BASE}/tv/{tmdb_id}/aggregate_credits", headers=get_headers(api_key))


async def get_show_light(tmdb_id: int, api_key: str = None, language: str | None = None,
                         cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    """Fetch base show details (includes last_episode_to_air / next_episode_to_air)."""
    params: dict = {}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/tv/{tmdb_id}", headers=get_headers(api_key), params=params or None,
                      cache_ttl=cache_ttl)


async def series_change_page(day, page, api_key):
    return await _get(f'{TMDB_BASE}/tv/changes', headers=get_headers(api_key),
                      params={'start_date': day, 'end_date': day, 'page': page}, cache_ttl=None)


async def series_change_history(native, first, last, api_key, *, season=False, page=1):
    path = f'/tv/season/{native}/changes' if season else f'/tv/{native}/changes'
    return await _get(TMDB_BASE + path, headers=get_headers(api_key),
                      params={'start_date': first, 'end_date': last, 'page': page}, cache_ttl=None)


async def get_movie_light(tmdb_id: int, api_key: str = None, language: str | None = None) -> dict:
    """Fetch base movie details without append_to_response (cheaper, used for translation backfill)."""
    params: dict = {}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/movie/{tmdb_id}", headers=get_headers(api_key), params=params or None)


async def get_title_aliases(kind: str, tmdb_id: int, api_key: str = None) -> dict:
    """Small, cached alias component shared across importer languages."""
    if kind not in ('movie', 'show'):
        raise ValueError('Expected movie or show')
    path = 'movie' if kind == 'movie' else 'tv'
    return await _get(f"{TMDB_BASE}/{path}/{tmdb_id}/alternative_titles", headers=get_headers(api_key))


async def get_on_air_today(page: int = 1, api_key: str = None, timezone: str = "UTC") -> dict:
    return await _get(f"{TMDB_BASE}/tv/airing_today", headers=get_headers(api_key), params={"page": page, "timezone": timezone})


async def get_popular_movies(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/movie/popular", headers=get_headers(api_key), params=params)


async def get_top_rated_movies(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/movie/top_rated", headers=get_headers(api_key), params=params)


async def get_popular_shows(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/tv/popular", headers=get_headers(api_key), params=params)


async def get_top_rated_shows(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/tv/top_rated", headers=get_headers(api_key), params=params)




async def search_movies(q: str, page: int = 1, year: int | None = None, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"query": q, "include_adult": "false", "page": page}
    if year:
        params["primary_release_year"] = year
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/search/movie", headers=get_headers(api_key), params=params)


async def resolve_movie_id(
    imdb_id: str | None,
    title: str | None,
    year: int | None = None,
    api_key: str | None = None,
) -> int | None:
    """Resolve an imported movie by IMDb, then exact title or the first search result."""
    if imdb_id:
        result = await find_by_external_id(imdb_id, "imdb_id", api_key=api_key)
        if result.get("movie_results"):
            return result["movie_results"][0]["id"]
    if title:
        result = await search_movies(title, year=year, api_key=api_key)
        matches = result.get("results")
        if matches:
            best = matches[0]
            for match in matches:
                if match.get("title", "").lower() == title.lower():
                    best = match
                    break
            return best["id"]
    return None


async def search_shows(q: str, page: int = 1, year: int | None = None, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"query": q, "include_adult": "false", "page": page}
    if year:
        params["first_air_date_year"] = year
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/search/tv", headers=get_headers(api_key), params=params)


async def search_collection(q: str, page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/search/collection", headers=get_headers(api_key), params={"query": q, "include_adult": "false", "page": page})


async def search_people(q: str, page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/search/person", headers=get_headers(api_key), params={"query": q, "include_adult": "false", "page": page})


async def search_company(q: str, page: int = 1, api_key: str = None) -> dict:
    """Search production companies / studios by name. TMDB has no equivalent
    network-search endpoint (see core/networks.py for how networks are found)."""
    return await _get(f"{TMDB_BASE}/search/company", headers=get_headers(api_key), params={"query": q, "page": page})


def poster_url(path: str, size: str = "w500") -> str | None:
    if not path:
        return None
    return f"{TMDB_IMAGE_BASE}/{size}{path}"


def preferred_poster_path(data: dict) -> str | None:
    """Return TMDB's ordinary localized poster selected for the title."""
    return data.get("poster_path")


async def get_person(person_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/person/{person_id}", headers=get_headers(api_key), params={"append_to_response": "combined_credits"})


async def get_movie_credits(movie_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{movie_id}/credits", headers=get_headers(api_key))


async def get_genre_list(api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/genre/movie/list", headers=get_headers(api_key))


async def get_now_playing(page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/now_playing", headers=get_headers(api_key), params={"page": page})


async def get_upcoming_movies(page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/upcoming", headers=get_headers(api_key), params={"page": page})


async def get_on_air_this_week(page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/tv/on_the_air", headers=get_headers(api_key), params={"page": page})


async def get_movie_recommendations(movie_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{movie_id}/recommendations", headers=get_headers(api_key))


async def get_show_recommendations(show_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/tv/{show_id}/recommendations", headers=get_headers(api_key))


async def discover_movies(
    page: int = 1,
    genre_id: int | None = None,
    genre_ids: list[int] | None = None,  # OR'd via TMDB's "|" syntax; takes priority over genre_id if both given
    year: int | None = None,
    min_rating: float | None = None,
    vote_count_min: int | None = None,
    vote_count_max: int | None = None,
    sort_by: str = "popularity.desc",
    watch_provider_id: int | None = None,
    watch_region: str = "US",
    with_original_language: str | None = None,
    with_companies: int | str | None = None,
    released_before: str | None = None,
    api_key: str = None,
    language: str | None = None,
    excluded_genre_ids: list[int] | tuple[int, ...] = (),
    minimum_runtime: int = 0,
) -> dict:
    params: dict = {
        "page": page,
        "sort_by": sort_by,
        "include_adult": "false",
        "vote_count.gte": vote_count_min if vote_count_min is not None else 50,
    }
    if excluded_genre_ids:
        from core.browse import MOVIE_GENRES
        allowed = MOVIE_GENRES
        excluded = sorted(set(excluded_genre_ids) & allowed)
        if excluded: params["without_genres"] = ",".join(map(str, excluded))
    if minimum_runtime:
        params["with_runtime.gte"] = minimum_runtime
    if genre_ids:
        params["with_genres"] = "|".join(str(g) for g in genre_ids)
    elif genre_id:
        params["with_genres"] = genre_id
    if year:
        params["primary_release_year"] = year
    if min_rating:
        params["vote_average.gte"] = min_rating
    if vote_count_max is not None:
        params["vote_count.lte"] = vote_count_max
    if watch_provider_id is not None:
        params["with_watch_providers"] = watch_provider_id
        params["watch_region"] = watch_region
    if with_original_language:
        params["with_original_language"] = with_original_language
    if with_companies is not None:
        params["with_companies"] = with_companies
    if released_before:
        params['primary_release_date.lte'] = released_before
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/discover/movie", headers=get_headers(api_key), params=params)


async def discover_shows(
    page: int = 1,
    genre_id: int | None = None,
    genre_ids: list[int] | None = None,  # OR'd via TMDB's "|" syntax; takes priority over genre_id if both given
    year: int | None = None,
    min_rating: float | None = None,
    vote_count_min: int | None = None,
    vote_count_max: int | None = None,
    sort_by: str = "popularity.desc",
    status: int | None = None,
    watch_provider_id: int | None = None,
    watch_region: str = "US",
    with_original_language: str | None = None,
    with_networks: int | None = None,
    with_companies: int | str | None = None,
    released_before: str | None = None,
    api_key: str = None,
    language: str | None = None,
    excluded_genre_ids: list[int] | tuple[int, ...] = (),
    minimum_runtime: int = 0,
) -> dict:
    params: dict = {
        "page": page,
        "sort_by": sort_by,
        "include_adult": "false",
        "vote_count.gte": vote_count_min if vote_count_min is not None else 50,
    }
    if excluded_genre_ids:
        from core.browse import TV_GENRES
        allowed = TV_GENRES
        excluded = sorted(set(excluded_genre_ids) & allowed)
        if excluded: params["without_genres"] = ",".join(map(str, excluded))
    if genre_ids:
        params["with_genres"] = "|".join(str(g) for g in genre_ids)
    elif genre_id:
        params["with_genres"] = genre_id
    if year:
        params["first_air_date_year"] = year
    if min_rating:
        params["vote_average.gte"] = min_rating
    if vote_count_max is not None:
        params["vote_count.lte"] = vote_count_max
    if status is not None:
        params["with_status"] = status
    if watch_provider_id is not None:
        params["with_watch_providers"] = watch_provider_id
        params["watch_region"] = watch_region
    if with_original_language:
        params["with_original_language"] = with_original_language
    if with_networks is not None:
        params["with_networks"] = with_networks
    if with_companies is not None:
        params["with_companies"] = with_companies
    if released_before:
        params['first_air_date.lte'] = released_before
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/discover/tv", headers=get_headers(api_key), params=params)


async def get_collection(collection_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/collection/{collection_id}", headers=get_headers(api_key))


async def get_network(network_id: int, api_key: str = None) -> dict:
    """TV network details (name, logo_path, origin_country, homepage)."""
    return await _get(f"{TMDB_BASE}/network/{network_id}", headers=get_headers(api_key))


async def get_company(company_id: int, api_key: str = None) -> dict:
    """Production company details (name, logo_path, origin_country, homepage)."""
    return await _get(f"{TMDB_BASE}/company/{company_id}", headers=get_headers(api_key))


async def get_company_images(company_id: int, api_key: str = None) -> dict:
    """Company logo variants with dimensions; cached separately from details."""
    return await _get(f"{TMDB_BASE}/company/{company_id}/images", headers=get_headers(api_key))


async def get_company_aliases(company_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/company/{company_id}/alternative_names", headers=get_headers(api_key))


async def get_title_images(tmdb_id: int, kind: str, api_key: str = None) -> dict:
    if kind not in ('movie', 'series'):
        raise ValueError('Unsupported screen media kind')
    endpoint = 'movie' if kind == 'movie' else 'tv'
    return await _get(f"{TMDB_BASE}/{endpoint}/{tmdb_id}/images", headers=get_headers(api_key),
                      params={'include_image_language': 'en,null'})


async def get_person_profile(person_id: int, api_key: str = None) -> dict:
    """Basic biography without downloading the entire filmography for backfills."""
    return await _get(f"{TMDB_BASE}/person/{person_id}", headers=get_headers(api_key))


async def get_person_images(person_id: int, api_key: str = None) -> dict:
    """Optional public portraits share the bounded cache and in-flight requests."""
    return await _get(f"{TMDB_BASE}/person/{person_id}/images", headers=get_headers(api_key), cache_ttl=86400)


async def get_movie_videos(tmdb_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{tmdb_id}/videos", headers=get_headers(api_key))


async def find_by_external_id(external_id: str, source: str, api_key: str = None) -> dict:
    """Find a movie or TV show by an external ID (imdb_id, tvdb_id, etc.)."""
    return await _get(f"{TMDB_BASE}/find/{external_id}", headers=get_headers(api_key), params={"external_source": source})


async def get_external_ids(tmdb_id: int, type: str, api_key: str = None) -> dict:
    """Fetch external IDs (IMDB, TVDB, etc.) for a movie or TV show."""
    path = "movie" if type == "movie" else "tv"
    return await _get(f"{TMDB_BASE}/{path}/{tmdb_id}/external_ids", headers=get_headers(api_key))


async def get_movie_watch_providers(movie_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{movie_id}/watch/providers", headers=get_headers(api_key))


async def get_movie_release_dates(movie_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{movie_id}/release_dates", headers=get_headers(api_key))


async def get_show_watch_providers(show_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/tv/{show_id}/watch/providers", headers=get_headers(api_key))
