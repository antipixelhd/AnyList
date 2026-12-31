"""Bounded server-only metadata clients. No user-controlled endpoints/queries."""

import asyncio
import copy
import hashlib
import json
import logging
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
import weakref

import httpx
from sqlalchemy import update, func

from core.config import settings
from core.fast_json import dumps_bytes, loads as json_loads
from core.http_tls import default_verification
from models.catalogue import MetadataProviderBudget
from .catalogue_normalize import (
    GAME_ARTWORK_VERSION,
    igdb_version_release,
    normalize_hardcover,
    normalize_igdb,
    normalize_rawg,
    normalize_tmdb,
    normalize_tvdb,
)

ATTRIBUTION = {
    "tmdb": {
        "name": "TMDB",
        "url": "https://www.themoviedb.org",
        "notice": "This product uses the TMDB API but is not endorsed or certified by TMDB.",
    },
    "tvdb": {"name": "TheTVDB", "url": "https://thetvdb.com"},
    "tvmaze": {"name": "TVmaze", "url": "https://www.tvmaze.com", "notice": "TVmaze data: CC BY-SA"},
    "igdb": {"name": "IGDB", "url": "https://www.igdb.com"},
    "hardcover": {"name": "Hardcover", "url": "https://hardcover.app"},
    "openlibrary": {"name": "Open Library", "url": "https://openlibrary.org"},
    "rawg": {"name": "RAWG", "url": "https://rawg.io"},
    "itad": {"name": "IsThereAnyDeal", "url": "https://isthereanydeal.com"},
}
INTERVALS = {
    "igdb": 0.3,
    "hardcover": 1.1,
    "openlibrary": 0.35,
    "rawg": 1.0,
    "itad": 0.5,
    "tmdb": 0.3,
    "tvdb": 0.5,
    "tvmaze": 0.5,
    "steam": 0.5,
    "steamgriddb": 0.3,
    "wikidata": 1.0,
    "wikidata_query": 1.0,
    "imdb": 1.0,
}
SUPPORT = {
    "tmdb": {"movie", "series"},
    "tvdb": {"movie", "series"},
    "igdb": {"game"},
    "rawg": {"game"},
    "hardcover": {"book"},
    "openlibrary": {"book"},
}


class ProviderError(Exception):
    """Only allowlisted codes cross logging/API boundaries, never HTTP bodies."""

    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class _PrivateRequests(logging.Filter):
    def filter(self, record):
        return not any(
            host in record.getMessage()
            for host in (
                "api.rawg.io",
                "api.isthereanydeal.com",
                "api.igdb.com",
                "id.twitch.tv",
                "api.hardcover.app",
                "api.themoviedb.org",
                "query.wikidata.org",
                "caching.graphql.imdb.com",
                "v3.sg.media-imdb.com",
                "api.steampowered.com",
                "partner.steam-api.com",
                "www.steamgriddb.com",
            )
        )


for _logger in ("httpx", "httpcore"):
    logging.getLogger(_logger).addFilter(_PrivateRequests())


_local_locks = {}
_local_next = {}
_local_igdb_slots = None
_cache = OrderedDict()
_provider_inflight: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, list]] = weakref.WeakKeyDictionary()
_MAX_PROVIDER_INFLIGHT = 128
_tokens = {}
_token_locks = {}
MAX_RESPONSE_BYTES = 4_000_000
MAX_CACHE_BYTES = 16_000_000


def retry_after_seconds(value, fallback):
    try:
        seconds = float(value)
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            seconds = (deadline - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return fallback
    # Retry-After must not produce NaN/Infinity or negative sleep durations.
    return max(0, min(seconds, 86400)) if seconds >= 0 else fallback


class ProviderHTTP:
    def __init__(self, client=None, session_factory=None):
        self.client = client
        self.session_factory = session_factory

    @staticmethod
    def open_client():
        return httpx.AsyncClient(
            timeout=httpx.Timeout(15, connect=5),
            follow_redirects=False,
            headers={"User-Agent": "AnyList catalogue/1"},
            verify=default_verification(),
        )

    @asynccontextmanager
    async def lane(self, provider):
        """Share budgets with reserved foreground capacity on database deployments."""
        if self.session_factory:
            from core.game_work import Priority, current, provider_slot
            if provider == 'tmdb' and current.get().priority >= Priority.RETRY:
                from core import tmdb
                await tmdb.wait_for_foreground()
            async with provider_slot(self.session_factory, provider):
                yield
            return
        if provider != 'igdb':
            async with self._budget_lane(provider):
                yield
            return
        global _local_igdb_slots
        if _local_igdb_slots is None:_local_igdb_slots=asyncio.Semaphore(2)
        # Bound local slot waiters before they occupy database connections.
        async with _local_igdb_slots:
            async with self._budget_lane(provider):
                pass
            yield

    @asynccontextmanager
    async def _budget_lane(self, provider):
        """In-memory fallback for clients without a database deployment."""
        interval = 1.1 if provider == "openlibrary" and not settings.openlibrary_contact_email else INTERVALS[provider]
        lock = _local_locks.setdefault(provider, asyncio.Lock())
        async with lock:
            while (delay := max(0, _local_next.get(provider, 0) - time.monotonic())):
                if delay > 5:
                    raise ProviderError('rate_limited', delay)
                await asyncio.sleep(delay)
            started = time.monotonic()
            try:
                yield
            finally:
                base = started if provider == 'igdb' else time.monotonic()
                _local_next[provider] = max(_local_next.get(provider, 0), base + interval)

    async def defer(self, provider, delay):
        """Share cooldowns; callers return a retry state without a long wait."""
        if self.session_factory:
            async with self.session_factory() as db:
                deadline = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=delay)
                await db.execute(update(MetadataProviderBudget).where(MetadataProviderBudget.provider == provider)
                    .values(next_request_at=func.greatest(MetadataProviderBudget.next_request_at, deadline)))
                await db.commit()
        else:
            _local_next[provider] = max(_local_next.get(provider, 0), time.monotonic() + delay)

    async def _request_uncached(self, provider, budget, method, url, key, *, cache, attempts, steam_result, raw_body, **kwargs):
        owned = self.client is None
        client = self.client or self.open_client()
        try:
            for attempt in range(attempts):
                try:
                    async with self.lane(budget):
                        async with client.stream(method, url, **kwargs) as response:
                            status = response.status_code
                            headers = response.headers
                            body = bytearray()
                            if status == 200:
                                length = headers.get("Content-Length", "")
                                if (
                                    length.isdigit()
                                    and int(length) > MAX_RESPONSE_BYTES
                                ):
                                    raise ProviderError("payload_too_large")
                                async for chunk in response.aiter_bytes(
                                    chunk_size=65536
                                ):
                                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                                        raise ProviderError("payload_too_large")
                                    body.extend(chunk)
                    if status in (429, 500, 502, 503, 504):
                        delay = retry_after_seconds(
                            headers.get("Retry-After", ""), 2**attempt
                        )
                        if status == 429:
                            await self.defer(budget, delay)
                        if attempt == attempts - 1 or delay > 5:
                            raise ProviderError(
                                "rate_limited" if status == 429 else "unavailable",
                                delay,
                            )
                        await asyncio.sleep(max(0.1, delay))
                        continue
                    if status != 200:
                        if (
                            provider in ("openlibrary", "tvmaze")
                            and status in (301, 302, 303, 307, 308)
                            and (provider == "openlibrary" and url.startswith("https://openlibrary.org/isbn/")
                                 or provider == "tvmaze" and url == "https://api.tvmaze.com/lookup/shows")
                        ):
                            return {"_redirect": headers.get("Location", "")}
                        raise ProviderError(
                            {
                                401: "unauthorized",
                                403: "forbidden",
                                404: "not_found",
                            }.get(status, "bad_response")
                        )
                    if steam_result and headers.get('x-eresult') != '1':
                        raise ProviderError('forbidden' if headers.get('x-eresult') == '15' else 'bad_response')
                    if raw_body:
                        return bytes(body)
                    try:
                        data = json_loads(body)
                    except ValueError:
                        raise ProviderError("invalid_json") from None
                    if isinstance(data, dict) and data.get("errors"):
                        raise ProviderError("graphql_error")
                    if cache:
                        _cache[key] = (
                            time.monotonic() + 600,
                            dumps_bytes(data),
                        )
                        while (
                            len(_cache) > 128
                            or sum(len(hit[1]) for hit in _cache.values())
                            > MAX_CACHE_BYTES
                        ):
                            _cache.popitem(last=False)
                    return data
                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.RemoteProtocolError,
                ):
                    if attempt == attempts - 1:
                        raise ProviderError("unavailable") from None
                    await asyncio.sleep(2**attempt)
        finally:
            if owned:
                await client.aclose()

    async def request(self, provider, method, url, *, cache=True, attempts=3, steam_result=False, raw_body=False, **kwargs):
        from core.local_authority import forbid_remote
        forbid_remote(provider)
        if type(attempts) is not int or not 1 <= attempts <= 3:
            raise ProviderError('invalid_request')
        # WDQS and the Action API are separate services. A query-service 429
        # must not prevent reading explicit entities from the Action API.
        budget = 'wikidata_query' if provider=='wikidata' and urlsplit(url).hostname=='query.wikidata.org' else provider
        # Cache keys are digests, never raw credentials. Max 128 responses, 10m.
        key = hashlib.sha256(
            json.dumps(
                [provider, method, url, kwargs, steam_result], sort_keys=True, default=str
            ).encode()
        ).hexdigest()
        if raw_body:
            cache = False
        hit = _cache.get(key)
        if cache and hit and hit[0] > time.monotonic():
            _cache.move_to_end(key)
            return json_loads(hit[1])
        if not cache:
            return await self._request_uncached(
                provider, budget, method, url, key,
                cache=False, attempts=attempts, steam_result=steam_result, raw_body=raw_body, **kwargs,
            )
        # Singleflight coalescing for cacheable cold fetches so concurrent misses
        # for the same upstream resource collapse into one provider request.
        loop = asyncio.get_running_loop()
        inflight = _provider_inflight.setdefault(loop, {})
        flight_key = (key, id(self.client) if self.client is not None else 0, attempts)
        entry = inflight.get(flight_key)
        if entry is None and len(inflight) >= _MAX_PROVIDER_INFLIGHT:
            return await self._request_uncached(
                provider, budget, method, url, key,
                cache=True, attempts=attempts, steam_result=steam_result, raw_body=False, **kwargs,
            )
        if entry is None:
            entry = [
                asyncio.create_task(
                    self._request_uncached(
                        provider, budget, method, url, key,
                        cache=True, attempts=attempts, steam_result=steam_result, raw_body=False, **kwargs,
                    )
                ),
                0,
            ]
            inflight[flight_key] = entry
        entry[1] += 1
        try:
            return copy.deepcopy(await asyncio.shield(entry[0]))
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                inflight.pop(flight_key, None)
                if not entry[0].done():
                    entry[0].cancel()
                entry[0].add_done_callback(lambda task: task.exception() if not task.cancelled() else None)


IGDB_FIELDS = (
    'age_ratings.organization.name,age_ratings.rating_category.rating,'
    'themes,'
    "id,slug,name,summary,first_release_date,version_parent,parent_game.name,parent_game.game_type.type,game_type.type,cover.url,genres.name,artworks.url,artworks.width,artworks.height,artworks.image_type,artworks.artwork_type,screenshots.url,screenshots.width,screenshots.height,platforms.name,platforms.platform_family.name,involved_companies.developer,involved_companies.publisher,involved_companies.supporting,involved_companies.porting,involved_companies.company.name,involved_companies.company.country,involved_companies.company.description,involved_companies.company.logo.url,external_games.uid,external_games.url,external_games.external_game_source.name,release_dates.date,release_dates.date_format.format,release_dates.y,release_dates.m,release_dates.d,release_dates.status.name,release_dates.region,release_dates.platform.name,collections.name,"
    + ",".join(
        f"{field}.{projection}"
        for field in (
            "dlcs",
            "expansions",
            "standalone_expansions",
            "remakes",
            "remasters",
            "expanded_games",
            "ports",
            "similar_games",
        )
        for projection in ("platforms.id", "name", "summary", "cover.url", "first_release_date", "game_type.type", "release_dates.date", "release_dates.date_format.format", "release_dates.y", "release_dates.m", "release_dates.d", "release_dates.status.name", "version_parent.name", "version_parent.summary", "version_parent.cover.url", "version_parent.first_release_date", "version_parent.game_type.type")
    )
    + ',remakes.parent_game.id,remasters.parent_game.id,expanded_games.parent_game.id'
    + ',ports.platforms.name,ports.platforms.platform_family.name,websites.url,'
      'bundles.id,bundles.name,bundles.game_type.type,bundles.themes,bundles.external_games.uid,bundles.external_games.url,'
      'bundles.external_games.external_game_source.name'
)
IGDB_ARTWORK_FIELDS = ('cover', 'artworks', 'screenshots')
IGDB_FIELDS_WITHOUT_ARTWORK = ','.join(field for field in IGDB_FIELDS.split(',')
    if field.split('.', 1)[0] not in IGDB_ARTWORK_FIELDS)


class CatalogueProviders:
    def __init__(self, http=None, tmdb_key=None, tvdb_key=None):
        self.http = http or ProviderHTTP()
        self.tmdb_key = tmdb_key or settings.tmdb_api_key
        self.tvdb_key = tvdb_key or settings.tvdb_api_key

    def validate(self, provider, kind):
        if kind not in SUPPORT.get(provider, set()):
            raise ProviderError("unsupported")
        from core.local_authority import is_local
        if is_local(provider):
            return
        required = {
            "tmdb": [self.tmdb_key],
            "tvdb": [self.tvdb_key],
            "igdb": [settings.igdb_client_id, settings.igdb_client_secret],
            "hardcover": [settings.hardcover_api_key],
            "rawg": [settings.rawg_api_key],
            "openlibrary": [],
        }
        if not all(required[provider]):
            raise ProviderError("not_configured")

    async def tmdb_season_cast(self, series_id, seasons):
        from core import tmdb

        resources = [f"season/{number}/aggregate_credits" for number in seasons]
        return await self.http.request(
            "tmdb", "GET", f"{tmdb.TMDB_BASE}/tv/{series_id}",
            headers=tmdb.get_headers(self.tmdb_key),
            params={"append_to_response": ",".join(resources)}, cache=False, attempts=2,
        )

    async def igdb(self, endpoint, query):
        from core.local_authority import forbid_remote
        forbid_remote("igdb")
        token_key = hashlib.sha256(
            (
                (settings.igdb_client_id or "")
                + ":"
                + (settings.igdb_client_secret or "")
            ).encode()
        ).hexdigest()
        lock = _token_locks.setdefault(token_key, asyncio.Lock())
        async with lock:
            cached = _tokens.get(token_key)
            if not cached or time.monotonic() >= cached[1]:
                t = await self.http.request(
                    "igdb",
                    "POST",
                    "https://id.twitch.tv/oauth2/token",
                    cache=False,
                    data={
                        "client_id": settings.igdb_client_id,
                        "client_secret": settings.igdb_client_secret,
                        "grant_type": "client_credentials",
                    },
                )
                if not isinstance(t, dict) or not t.get("access_token"):
                    raise ProviderError("unauthorized")
                cached = (
                    t["access_token"],
                    time.monotonic() + max(1, int(t.get("expires_in", 0)) - 60),
                )
                _tokens[token_key] = cached
                while len(_tokens) > 8:
                    _tokens.pop(next(iter(_tokens)))
        token = cached[0]
        try:
            result = await self.http.request(
                "igdb",
                "POST",
                "https://api.igdb.com/v4/" + endpoint,
                headers={
                    "Client-ID": settings.igdb_client_id,
                    "Authorization": "Bearer " + token,
                },
                content=query,
            )
        except ProviderError as e:
            if e.code != "unauthorized":
                raise
            _tokens.pop(token_key, None)
            # One forced exchange only. Invalid credentials cannot recurse.
            t = await self.http.request(
                "igdb",
                "POST",
                "https://id.twitch.tv/oauth2/token",
                cache=False,
                data={
                    "client_id": settings.igdb_client_id,
                    "client_secret": settings.igdb_client_secret,
                    "grant_type": "client_credentials",
                },
            )
            token = t.get("access_token")
            if not token:
                raise ProviderError("unauthorized")
            _tokens[token_key] = (
                token,
                time.monotonic() + max(1, int(t.get("expires_in", 0)) - 60),
            )
            result = await self.http.request(
                "igdb",
                "POST",
                "https://api.igdb.com/v4/" + endpoint,
                headers={
                    "Client-ID": settings.igdb_client_id,
                    "Authorization": "Bearer " + token,
                },
                content=query,
            )
        if not isinstance(result, list):
            raise ProviderError("bad_response")
        return result

    async def hardcover(self, query, variables=None):
        token = (settings.hardcover_api_key or "").removeprefix("Bearer ")
        data = await self.http.request(
            "hardcover",
            "POST",
            "https://api.hardcover.app/v1/graphql",
            headers={"Authorization": "Bearer " + token},
            json={"query": query, "variables": variables or {}},
        )
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            raise ProviderError("bad_response")
        return data["data"]

    async def search(self, provider, kind, query, page=1, limit=20):
        self.validate(provider, kind)
        if not 1 <= page <= 100 or not 1 <= limit <= 50 or not 1 <= len(query) <= 200:
            raise ProviderError("invalid_request")
        if provider == "openlibrary":
            from .openlibrary import search

            return await search(self.http, query, page, limit)
        if provider == "igdb":
            from core.local_authority import is_local

            if is_local("igdb"):
                from core.game_local_browse import local_search
                from db import AsyncSessionLocal

                return await local_search(
                    self.http.session_factory or AsyncSessionLocal,
                    query,
                    page=page,
                    limit=limit,
                )
            from core.game_types import search_candidate, candidate_fields
            from core.game_search import broader_query, matches_partial, rank
            fields=candidate_fields('id,name,cover.url,first_release_date,game_type.type')
            rows = await self.igdb(
                "games",
                f"search {json.dumps(query)}; fields {fields}; limit {limit}; offset {(page - 1) * limit};",
            )
            results = {}
            for row in rows:
                if candidate := search_candidate(row):
                    results.setdefault(candidate['external_id'], candidate)
            # IGDB search can return no matches while a user types the last
            # word ("Elden R"). One bounded broader query recovers prefix
            # candidates; it never establishes cross-provider identity.
            if not results and page==1 and (broader:=broader_query(query)):
                fallback=await self.igdb('games',f'search {json.dumps(broader)}; fields {fields}; limit {limit}; offset 0;')
                for row in fallback:
                    candidate=search_candidate(row)
                    if candidate and matches_partial(query,candidate['name']):
                        results.setdefault(candidate['external_id'],candidate)
            return sorted(results.values(),key=lambda row:-rank(query,row['name']))
        if provider == "hardcover":
            d = await self.hardcover(
                'query($q:String!,$page:Int!,$limit:Int!){ search(query:$q,query_type:"Book",page:$page,per_page:$limit){results} }',
                {"q": query, "page": page, "limit": limit},
            )
            search = d.get("search") or {}
            results = search.get("results") or {}
            if isinstance(results, str):
                try:
                    results = json.loads(results)
                except ValueError:
                    raise ProviderError("bad_response") from None
            return [
                {
                    "external_id": str(h["document"]["id"]),
                    "name": h["document"]["title"],
                    "image_url": (h["document"].get("image") or {}).get("url"),
                }
                for h in results.get("hits", [])
            ][:limit]
        if provider == "rawg":
            d = await self.http.request(
                "rawg",
                "GET",
                "https://api.rawg.io/api/games",
                params={
                    "key": settings.rawg_api_key,
                    "search": query,
                    "page": page,
                    "page_size": min(limit, 40),
                },
            )
            return [
                {
                    "external_id": str(r["id"]),
                    "name": r["name"],
                    "image_url": r.get("background_image"),
                }
                for r in d.get("results", [])
            ][:limit]
        if provider == "tmdb":
            from core import tmdb

            async with self.http.lane("tmdb"):
                d = (
                    await tmdb.search_movies(query, api_key=self.tmdb_key, page=page)
                    if kind == "movie"
                    else await tmdb.search_shows(
                        query, api_key=self.tmdb_key, page=page
                    )
                )
            return [
                {"external_id": str(r["id"]), "name": r.get("title") or r.get("name")}
                for r in d.get("results", [])
            ][:limit]
        from core import tvdb

        async with self.http.lane("tvdb"):
            rows = await (tvdb.search_movies(query, self.tvdb_key) if kind == "movie" else tvdb.search_series(query, self.tvdb_key))
        return [
            {
                "external_id": str(r["tvdb_id"]),
                "name": r["title"],
                "image_url": r.get("image_url"),
            }
            for r in rows[(page - 1) * limit : page * limit]
        ]

    async def detail(self, provider, kind, external_id, *, credit_groups=None,on_primary=None,primary_only=False,
                     include_artwork=True):
        self.validate(provider, kind)
        if provider == "openlibrary":
            from .openlibrary import detail

            return await asyncio.wait_for(detail(self.http, external_id), timeout=120)
        if not str(external_id).isdigit() or int(external_id) <= 0:
            raise ProviderError("invalid_request")
        return await asyncio.wait_for(
            self._detail(provider, kind, int(external_id), credit_groups=credit_groups,on_primary=on_primary,
                primary_only=primary_only,include_artwork=include_artwork), timeout=120
        )

    async def openlibrary_isbn(self, value):
        from .openlibrary import lookup_isbn

        return await lookup_isbn(self.http, value)

    async def openlibrary_editions_page(self, external_id, page):
        from .openlibrary import detail

        return await asyncio.wait_for(detail(self.http, external_id, page), timeout=120)

    async def _detail(self, provider, kind, id, *, credit_groups=None,on_primary=None,primary_only=False,
                      include_artwork=True):
        if provider == "igdb":
            from core.game_types import igdb_game_class
            from core.game_release_dates import VERSION as RELEASE_VERSION
            from core.game_edition_sources import (
                ATTRIBUTE, EDITION_CLASSES, VERSION as EDITION_SOURCE_VERSION, WORKS_BUNDLE_ATTRIBUTE,
                WORKS_BUNDLE_VERSION, edition_sources, steam_bundle_sources, verify_works_bundle, works_bundle_candidate,
            )
            fields = IGDB_FIELDS if include_artwork else IGDB_FIELDS_WITHOUT_ARTWORK
            rows = await self.igdb("games", f"fields {fields}; where id = {id}; limit 1;")
            if not rows:
                raise ProviderError("not_found")
            raw = rows[0]
            version = None
            if raw.get("version_parent"):
                version = raw
                rows = await self.igdb(
                    "games",
                    f"fields {IGDB_FIELDS}; where id = {int(raw['version_parent'])}; limit 1;",
                )
                if not rows:
                    raise ProviderError("not_found")
                raw = rows[0]
                if raw.get("version_parent"):
                    raise ProviderError("identity_conflict")
            game_class = igdb_game_class(raw)
            if game_class in EDITION_CLASSES:
                sources, bundle = edition_sources(raw)
            elif game_class in ('game', 'bundle', 'standalone_expansion', 'remake', 'remaster', 'port'):
                # Main games and chapter-like records can be members of a
                # Steam-backed IGDB bundle without carrying their own Steam
                # external_games row. Keep the relation as evidence on the
                # member work without creating an orphaned bundle stub entity.
                sources, _ = steam_bundle_sources(raw) if game_class != 'bundle' else (None, None)
                bundle = None
            else:
                sources, bundle = (None, None)

            def document():
                doc=normalize_igdb(raw)
                if sources is not None:
                    doc['work']['attributes'][ATTRIBUTE] = sources
                    if bundle:
                        doc['edition_steam_bundle'] = bundle
                if version:
                    doc['releases'].append(igdb_version_release(version))
                    identities = doc['work']['identities']
                    has_app = any(x['namespace'] == 'steam.app' for x in identities)
                    identities.extend(x for x in normalize_igdb(version)['work']['identities']
                        if x not in identities and not (has_app and x['namespace'] == 'steam.app'))
                return doc
            raw['_coverage']={'primary_complete':True,'source_game_id':str(raw['id']),
                'characters_complete':False,'release_dates':'provider_projection','release_precision_version':RELEASE_VERSION,'artwork_policy_version':GAME_ARTWORK_VERSION,'contributors':'companies_only',
                'children_complete':all(isinstance(raw.get(field,[]),list) and all(
                    isinstance(child,dict) and child.get('id') and child.get('name') and igdb_game_class(child)!='unknown'
                    for child in raw.get(field,[])) for field in ('dlcs','expansions'))}
            if game_class in ('game', 'standalone_expansion', 'remake', 'remaster', 'expanded_game', 'port'):
                from core.game_edition_sources import BUNDLE_SOURCE_VERSION
                raw['_coverage']['bundle_source_version'] = BUNDLE_SOURCE_VERSION
            if sources is not None:
                raw['_coverage']['edition_source_version'] = EDITION_SOURCE_VERSION
            if primary_only:
                # Imported membership needs its game header, not a career graph.
                raw['_coverage'].update(primary_only=True,contributors='not_requested')
                doc=document()
                doc['credits']=[]
                return doc,{'game':raw,'version':version}
            if on_primary:await on_primary(document(),{'game':raw,'version':version})
            raw["_characters"], complete = await self._igdb_pages(
                "characters",
                f"fields id,name,description,mug_shot.url; where games = ({raw['id']}); sort id asc;",
            )
            raw['_coverage']['characters_complete']=complete
            doc = document()
            if works_bundle_candidate(game_class, sources):
                raw['_coverage']['works_bundle_version'] = WORKS_BUNDLE_VERSION
                try:
                    async with asyncio.timeout(8):
                        proof = await verify_works_bundle(self.igdb, raw, sources)
                except (ProviderError, TimeoutError):
                    # Missing evidence leaves Works visible. A provider failure
                    # does not erase a previous proof for the same store link.
                    pass
                else:
                    doc['work']['attributes'][WORKS_BUNDLE_ATTRIBUTE] = proof
            # Only the deferred metadata path needs discovery evidence.
            if on_primary and game_class == 'bundle' and version is None:
                from core.game_release_bundles import VERSION, verify

                raw['_coverage']['release_bundle_version'] = VERSION
                try:
                    async with asyncio.timeout(8):
                        doc['release_bundle'] = await verify(self.igdb, raw)
                except (ProviderError, TimeoutError):
                    # Incomplete membership leaves any previous proof intact.
                    pass
            return doc, {"game": raw, "version": version}
        if provider == "hardcover":
            d = await self.hardcover(
                "query($id:Int!){books(where:{id:{_eq:$id}},limit:1){id canonical_id title description release_date pages cached_image}}",
                {"id": id},
            )
            if not d.get("books"):
                raise ProviderError("not_found")
            raw = d["books"][0]
            alias_id = None
            if raw.get("canonical_id") and raw["canonical_id"] != id:
                alias_id = id
                id = raw["canonical_id"]
                d = await self.hardcover(
                    "query($id:Int!){books(where:{id:{_eq:$id}},limit:1){id canonical_id title description release_date pages cached_image}}",
                    {"id": id},
                )
                if not d.get("books"):
                    raise ProviderError("not_found")
                raw = d["books"][0]
                if raw.get("canonical_id") and raw["canonical_id"] != id:
                    raise ProviderError("identity_conflict")
            coverage = {}
            queries = [
                (
                    "_contributions",
                    "contributions",
                    f'contributable_id:{{_eq:{id}}},contributable_type:{{_eq:"Book"}}',
                    "id contribution author {id name bio cached_image}",
                ),
                (
                    "_editions",
                    "editions",
                    f"book_id:{{_eq:{id}}}",
                    "id book_id title edition_format pages release_date isbn_10 isbn_13 cached_image publisher {id name} language {code2}",
                ),
                (
                    "_characters",
                    "book_characters",
                    f"book_id:{{_eq:{id}}}",
                    "id spoiler only_mentioned character {id name biography image_id}",
                ),
                (
                    "_series",
                    "book_series",
                    f"book_id:{{_eq:{id}}}",
                    "id position compilation series {id name description}",
                ),
            ]
            for key, table, where, fields in queries:
                (
                    raw[key],
                    coverage[key.removeprefix("_") + "_complete"],
                ) = await self._hc_pages(table, where, fields)
            edition_ids = [e["id"] for e in raw["_editions"]]
            if edition_ids:
                (
                    raw["_edition_contributions"],
                    coverage["edition_contributions_complete"],
                ) = await self._hc_pages(
                    "contributions",
                    "contributable_id:{_in:"
                    + json.dumps(edition_ids)
                    + '},contributable_type:{_eq:"Edition"}',
                    "id contributable_id contribution author {id name bio cached_image}",
                )
            image_ids = sorted(
                {
                    c["character"]["image_id"]
                    for c in raw["_characters"]
                    if c.get("character", {}).get("image_id")
                }
            )
            if image_ids:
                d = await self.hardcover(
                    "query {images(where:{id:{_in:"
                    + json.dumps(image_ids)
                    + "}},limit:250){id url}}"
                )
                images = {x["id"]: x for x in d.get("images", [])}
                for c in raw["_characters"]:
                    if c.get("character"):
                        c["character"]["_image"] = images.get(
                            c["character"].get("image_id")
                        )
            raw["_coverage"] = coverage
            doc = normalize_hardcover(raw)
            if alias_id:
                from .catalogue_normalize import identity

                doc["work"]["identities"].append(identity("hardcover.book", alias_id))
            return doc, raw
        if provider == "rawg":
            raw = await self.http.request(
                "rawg",
                "GET",
                f"https://api.rawg.io/api/games/{id}",
                params={"key": settings.rawg_api_key},
            )
            stores = []
            complete = False
            for page in range(1, 6):
                d = await self.http.request(
                    "rawg",
                    "GET",
                    f"https://api.rawg.io/api/games/{id}/stores",
                    params={
                        "key": settings.rawg_api_key,
                        "page": page,
                        "page_size": 40,
                    },
                )
                stores.extend(d.get("results", []))
                if not d.get("next"):
                    complete = True
                    break
            raw["_stores"] = stores
            raw["_stores_complete"] = complete
            return normalize_rawg(raw), raw
        if provider == "tmdb":
            from core import tmdb

            async with self.http.lane("tmdb"):
                raw = (
                    await tmdb.get_movie(id, self.tmdb_key)
                    if kind == "movie"
                    else await tmdb.get_show(id, self.tmdb_key)
                )
            if kind == "series":
                # Aggregate roles preserve each performance; regular credits do
                # not claim all season/episode appearances.
                async with self.http.lane("tmdb"):
                    raw = {
                        **raw,
                        "aggregate_credits": await tmdb.get_show_aggregate_credits(
                            id, self.tmdb_key
                        ),
                    }
            return normalize_tmdb(raw, kind), raw
        from core import tvdb

        async with self.http.lane("tvdb"):
            raw = await (tvdb.get_movie(id, self.tvdb_key) if kind == "movie" else tvdb.get_series(id, self.tvdb_key))
        # Verify cross-provider people by authoritative IDs, never by names.
        # Include principal crew as well as cast so filmmakers receive the same
        # verified identity bridge. Bound optional enrichment per title.
        people = {}
        provisional = normalize_tvdb(raw, kind)
        from core.screen_metadata_policy import credit_group
        principal_people = {str(c['contributor']['identities'][0]['external_id'])
                            for c in provisional['credits']
                            if c['contributor']['kind'] == 'person' and c['attributes']['principal']
                            and (credit_groups is None or credit_group(c) in credit_groups)}
        counts = {True: 0, False: 0}
        person_ids = []
        for member in sorted(raw.get("characters") or [], key=lambda p: p.get("sort") or 0):
            pid = member.get("peopleId") or member.get("personId")
            if not pid or str(pid) in people or str(pid) not in principal_people:
                continue
            acting = member.get('type') == 3
            if counts[acting] >= 12:
                continue
            counts[acting] += 1
            person_ids.append(str(pid))

        enrichment_sem = asyncio.Semaphore(8)

        async def fetch_person(pid):
            try:
                async with enrichment_sem:
                    async with self.http.lane("tvdb"):
                        value = await tvdb.get_person(int(pid), self.tvdb_key)
                if str(value.get('id')) != pid:
                    return pid, {}
                return pid, value
            except Exception:
                # Retain title credits when optional people enrichment fails.
                return pid, {}

        if person_ids:
            people.update(dict(await asyncio.gather(*(fetch_person(pid) for pid in person_ids))))
        companies = {}
        company_ids = [c['contributor']['identities'][0]['external_id'] for c in provisional['credits']
                       if c['contributor']['kind'] == 'organization' and c['role'] == 'producer'
                       and (credit_groups is None or 'organizations' in credit_groups)][:4]

        async def fetch_company(native):
            try:
                async with enrichment_sem:
                    async with self.http.lane('tvdb'):
                        company = await tvdb.get_company(int(native), self.tvdb_key)
                return native, company if str(company.get('id')) == str(native) else None
            except Exception:
                return native, None  # Optional identity evidence must not fail title credits.

        if company_ids:
            companies.update({native: company for native, company in await asyncio.gather(
                *(fetch_company(native) for native in company_ids)
            ) if company is not None})
        raw = {**raw, "_people": people, '_companies': companies}
        return normalize_tvdb(raw, kind), raw

    async def book_editions_page(self, id, page):
        """Resume a book with more editions than the ordinary detail bound."""
        if not isinstance(id, int) or id <= 0 or not 1 <= page <= 10000:
            raise ProviderError("invalid_request")
        return await asyncio.wait_for(self._book_editions_page(id, page), timeout=120)

    async def _book_editions_page(self, id, page):
        d = await self.hardcover(
            "query($id:Int!){books(where:{id:{_eq:$id}},limit:1){id canonical_id title description release_date pages cached_image}}",
            {"id": id},
        )
        if not d.get("books"):
            raise ProviderError("not_found")
        raw = d["books"][0]
        alias_id = None
        if raw.get("canonical_id") and raw["canonical_id"] != id:
            alias_id = id
            id = raw["canonical_id"]
            d = await self.hardcover(
                "query($id:Int!){books(where:{id:{_eq:$id}},limit:1){id canonical_id title description release_date pages cached_image}}",
                {"id": id},
            )
            if not d.get("books"):
                raise ProviderError("not_found")
            raw = d["books"][0]
            if raw.get("canonical_id") and raw["canonical_id"] != id:
                raise ProviderError("identity_conflict")
        fields = "id book_id title edition_format pages release_date isbn_10 isbn_13 cached_image publisher {id name} language {code2}"
        d = await self.hardcover(
            "query {editions(where:{book_id:{_eq:"
            + str(id)
            + "}},limit:50,offset:"
            + str((page - 1) * 50)
            + ",order_by:{id:asc}){"
            + fields
            + "}}"
        )
        raw["_editions"] = d.get("editions", [])
        ids = [e["id"] for e in raw["_editions"]]
        if ids:
            raw["_edition_contributions"], complete = await self._hc_pages(
                "contributions",
                "contributable_id:{_in:"
                + json.dumps(ids)
                + '},contributable_type:{_eq:"Edition"}',
                "id contributable_id contribution author {id name bio cached_image}",
            )
        else:
            complete = True
        raw["_coverage"] = {
            "edition_page": page,
            "next_edition_page": page + 1 if len(raw["_editions"]) == 50 else None,
            "edition_contributions_complete": complete,
        }
        doc = normalize_hardcover(raw)
        if alias_id:
            from .catalogue_normalize import identity

            doc["work"]["identities"].append(identity("hardcover.book", alias_id))
        return doc, raw

    async def _igdb_pages(self, endpoint, query):
        out = []
        for page in range(5):
            rows = await self.igdb(endpoint, f"{query} limit 50; offset {page * 50};")
            out.extend(rows)
            if len(rows) < 50:
                return out, True
        return out, False

    async def _hc_pages(self, table, where, fields):
        out = []
        for page in range(5):
            query = (
                "query {"
                + table
                + "(where:{"
                + where
                + "},limit:50,offset:"
                + str(page * 50)
                + ",order_by:{id:asc}){"
                + fields
                + "}}"
            )
            d = await self.hardcover(query)
            rows = d.get(table, [])
            out.extend(rows)
            if len(rows) < 50:
                return out, True
        return out, False

    async def steam_prices(self, appid, country):
        from core.countries import country_code
        country=country_code(country) if isinstance(country,str) else None
        if not country:raise ProviderError('invalid_request')
        return await asyncio.wait_for(self._steam_prices(appid, country), timeout=120)

    async def _steam_prices(self, appid, country):
        if not settings.itad_api_key:
            raise ProviderError("not_configured")
        if (
            not str(appid).isdigit()
            or int(appid) <= 0
            or not isinstance(country,str)
            or len(country) != 2
            or not country.isalpha()
        ):
            raise ProviderError("invalid_request")
        params = {"key": settings.itad_api_key}
        lookup = await self.http.request(
            "itad",
            "GET",
            "https://api.isthereanydeal.com/games/lookup/v1",
            params={**params, "appid": str(appid)},
        )
        from core.itad_prices import game_id,normalized
        gid = game_id(lookup)
        # Steam is shop 61 in the current official catalogue, verified live.
        params.update(country=country.upper(), shops="61")
        # Independent components share the existing provider budget. Overlap
        # network latency rather than waiting for prices before requesting lows.
        tasks=[asyncio.create_task(self.http.request('itad','POST',f'https://api.isthereanydeal.com/games/{path}',
            params=params,json=[gid])) for path in ('prices/v3','storelow/v2')]
        try:prices,lows=await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
        return {
            **normalized(gid,prices,lows),
            "payload": {"lookup": lookup, "prices": prices, "storelow": lows},
        }
