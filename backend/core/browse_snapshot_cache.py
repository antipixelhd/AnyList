"""Public first pages only. Apply live account state to a fresh copy on every read."""
import asyncio
import copy
import hashlib
from datetime import date

from core import browse, tmdb
from core.config import settings
from core.discovery_policy import BROWSE_POLICY_VERSION
from core.fast_json import dumps_bytes, loads as json_loads
from core.mdblist_discovery import feed_identity
from core.release_snapshots import ReleaseSnapshots

# The hourly job refreshes before expiry. Every identity also rolls at midnight.
TTL = 75 * 60


def identity(options, *, timeline=False):
    """Public first pages: default category shelves and today's Newest/Timeline (including genres)."""
    key = options.get('key')
    if (not isinstance(key, str) or not key or options.get('min_score') or options.get('unfiltered')
            or not options.get('audience_curation', True)):
        return None
    day = date.today().isoformat()
    kind = options['media_type']
    if timeline:
        genres = options.get('genres') or ()
        if (options.get('sort') != 'newest' or options.get('end') not in (None, day)
                or options.get('page') != 1 or not options.get('include_returning', True)
                or any(type(value) is not int for value in genres)
                or any(options.get(f) for f in ('term', 'source', 'cursor', 'start',
                                                'status', 'provider', 'cinema'))):
            return None
        scope = ('timeline', tuple(sorted(genres))) if genres else 'timeline'
    else:
        mdblist_key = options.get('mdblist_key')
        if (not isinstance(mdblist_key, str) or not mdblist_key
                or options.get('end') not in (None, day)
                or any(options.get(f) for f in ('term', 'source', 'cursor', 'genres', 'start',
                                                'status', 'provider', 'cinema'))):
            return None
        scope = feed_identity(kind, 'popular', mdblist_key)
    return ('display-v3', BROWSE_POLICY_VERSION, day, scope, kind, options['region'],
            options['show_anime'], options['min_runtime'], tuple(sorted(options['excluded_genres'])),
            options.get('min_votes', 0), options.get('min_popularity', 0),
            bool(options.get('require_release')), bool(options.get('require_poster')),
            bool(options.get('include_rereleases')), hashlib.sha256(options['key'].encode()).digest())


def valid_payload(value):
    if not isinstance(value, dict) or value.get('notice') or value.get('incomplete'):
        return False
    if 'sections' in value:
        shelves = value['sections']
        return (isinstance(value.get('facets'), dict) and valid_payload(value.get('timeline'))
                and isinstance(shelves, list) and len(shelves) == 4 and
                all(isinstance(s, dict) and s.get('filters', {}).get('sort') == spec['sort']
                    and valid_cards(s.get('results'), 6)
                    for s, (_, spec) in zip(shelves, browse.section_specs())))
    return (value.get('page') == 1 and value.get('source') == 'remote'
            and isinstance(value.get('has_more'), bool)
            and (not value['has_more'] or bool(value.get('cursor')))
            and valid_cards(value.get('results'), browse.PAGE_SIZE))


def valid_cards(rows, limit):
    return isinstance(rows, list) and 0 < len(rows) <= limit and all(
        isinstance(row, dict) and row.get('type') in ('movie', 'series') and row.get('title')
        and not row.get('adult') and not row.get('score') and not row.get('list_status')
        and not {'entry', 'editor_library', 'favorite', 'notes'}.intersection(row) for row in rows)


_memory = tmdb._TTLCache(maxsize=64, compressed_json=True, max_bytes=12 * 1024 * 1024, budget_name="browse_snapshots")
_files = ReleaseSnapshots(lambda: settings.data_dir / 'browse-snapshots', accept=valid_payload, max_age=TTL)
PROVIDER_TTL = 24 * 3600


def _valid_providers(value):
    return (isinstance(value, list) and all(
        isinstance(item, dict) and type(item.get('id')) is int and isinstance(item.get('name'), str)
        for item in value))


_provider_memory = tmdb._TTLCache(maxsize=64, compressed_json=True, max_bytes=2 * 1024 * 1024, budget_name="browse_providers")
_provider_files = ReleaseSnapshots(
    lambda: settings.data_dir / 'browse-provider-facets', accept=_valid_providers, max_age=PROVIDER_TTL)


def _mem_key(key):
    return ReleaseSnapshots.digest(key)


async def read_saved(key):
    if key is None:
        return None
    mkey = _mem_key(key)
    value = _memory.get(mkey)
    if value is not None:
        return value
    saved = await _files.read(key)
    if saved:
        value, age = saved
        _memory.set(mkey, value, TTL - age)
        return value


async def save(key, value):
    if key is None or not valid_payload(value):
        return
    # Local cards can include timestamps. Never let a private overlay mutate a
    # pending disk write or a later request, including requests on other workers.
    public = json_loads(dumps_bytes(value))
    _memory.set(_mem_key(key), public, TTL)
    await _files.write(key, public)


async def provider_options(media_type, region, key):
    if not key:
        return [], 'A TMDB key is needed to load streaming services.'
    cache_key = ('providers-v1', media_type, region)
    mkey = _mem_key(cache_key)
    cached = _provider_memory.get(mkey)
    if cached is not None:
        return cached, None
    saved = await _provider_files.read(cache_key)
    if saved:
        items, age = saved
        _provider_memory.set(mkey, items, PROVIDER_TTL - age)
        return items, None
    try:
        kind = 'movie' if media_type == 'movie' else 'tv'
        data = await tmdb._get(f"{tmdb.TMDB_BASE}/watch/providers/{kind}",
                               headers=tmdb.get_headers(key), params={'watch_region': region})
        items = [{'id': p['provider_id'], 'name': p['provider_name']} for p in data.get('results', [])]
        if items:
            _provider_memory.set(mkey, items, PROVIDER_TTL)
            await _provider_files.write(cache_key, items)
        return items, None
    except Exception:
        return [], 'Streaming services are temporarily unavailable.'


async def warm_from_disk(*, limit: int = 64) -> int:
    """Pre-load fresh Browse & watch-provider disk snapshots into RAM on boot."""
    warmed = 0
    for digest_key, payload, remaining in await _files.load_all_fresh(limit=limit):
        _memory.set(digest_key, payload, remaining)
        warmed += 1
    for digest_key, items, remaining in await _provider_files.load_all_fresh(limit=limit):
        _provider_memory.set(digest_key, items, remaining)
        warmed += 1
    return warmed


async def facets(db, media_type, region, providers, genres=()):
    services, notice = providers
    allowed = browse.MOVIE_GENRES if media_type == 'movie' else browse.TV_GENRES
    options = [{'id': i, 'name': browse.GENRES[i]} for i in sorted(allowed, key=browse.GENRES.get)]
    options.extend({'id': value, 'name': value[5:]} for value in genres if isinstance(value, str))
    return {'genres': options, 'providers': services or await browse.local_providers(db, region), 'notice': notice}


_sections_inflight: dict[tuple, asyncio.Task] = {}


def sections_identity(options):
    """RAM cache key for non-streaming Browse shelves, including local-only installs without MDBList."""
    if (options.get('min_score') or options.get('unfiltered')
            or not options.get('audience_curation', True)):
        return None
    day = date.today().isoformat()
    if (options.get('end') not in (None, day)
            or any(options.get(f) for f in ('term', 'source', 'cursor', 'genres', 'start',
                                            'status', 'provider', 'cinema'))):
        return None
    kind = options['media_type']
    key = options.get('key')
    key_digest = hashlib.sha256(key.encode()).digest() if isinstance(key, str) and key else b'no-tmdb'
    mdblist_key = options.get('mdblist_key')
    scope = (
        feed_identity(kind, 'popular', mdblist_key)
        if isinstance(mdblist_key, str) and mdblist_key
        else 'no-mdblist'
    )
    return ('sections-v1', BROWSE_POLICY_VERSION, day, scope, kind, options['region'],
            options['show_anime'], options['min_runtime'], tuple(sorted(options['excluded_genres'])),
            options.get('min_votes', 0), options.get('min_popularity', 0),
            bool(options.get('require_release')), bool(options.get('require_poster')),
            bool(options.get('include_rereleases')), key_digest)


async def read_sections(db, viewer, options):
    """Serve non-streaming Browse sections from the shared snapshot cache when fresh."""
    from core.tracking_editor import attach_contributor_editor_context
    key = identity(options)
    cached = await read_saved(key)
    if cached:
        rows = [row for shelf in cached['sections'] for row in shelf['results']]
        await attach_contributor_editor_context(db, viewer, rows, include_background=True)
        return {'sections': cached['sections'], 'notice': None}
    skey = sections_identity(options)
    if skey is not None:
        sections_only = _memory.get(('sections-only', _mem_key(skey)))
        if sections_only is not None:
            rows = [row for shelf in sections_only['sections'] for row in shelf['results']]
            await attach_contributor_editor_context(db, viewer, rows, include_background=True)
            return {'sections': sections_only['sections'], 'notice': sections_only.get('notice')}
    return None


def save_sections(options, payload):
    """Cache public non-streaming Browse sections in RAM when complete and viewer-free."""
    skey = sections_identity(options)
    if skey is None or not isinstance(payload, dict) or payload.get('notice'):
        return
    shelves = payload.get('sections')
    if (
        isinstance(shelves, list)
        and len(shelves) == 4
        and all(isinstance(s, dict) and valid_cards(s.get('results'), 6) for s in shelves)
    ):
        _memory.set(('sections-only', _mem_key(skey)), json_loads(dumps_bytes({'sections': shelves, 'notice': None})), TTL)


async def load_or_build_sections(db, viewer, options, builder):
    """Serve Browse sections from RAM or build once with singleflight coalescing, then attach viewer overlay."""
    from core.tracking_editor import attach_contributor_editor_context

    cached = await read_sections(db, viewer, options)
    if cached is not None:
        return cached
    skey = sections_identity(options)
    if skey is None:
        return await builder(db, viewer, **options)

    flight_key = _mem_key(skey)
    task = _sections_inflight.get(flight_key)
    if task is None:
        async def _build():
            public = await builder(db, None, **options)
            save_sections(options, public)
            return public
        task = asyncio.create_task(_build())
        _sections_inflight[flight_key] = task
        try:
            public = await task
        finally:
            if _sections_inflight.get(flight_key) is task:
                _sections_inflight.pop(flight_key, None)
    else:
        public = await asyncio.shield(task)

    if viewer is None:
        # ``public`` was built with a viewer-free request and is never retained
        # as a live object by the compressed RAM cache. Avoid a full deepcopy on
        # the anonymous hot path.
        return public
    # Keep viewer state detached from the shared public snapshot. The fast JSON
    # codec is materially cheaper than recursively copying large shelf payloads.
    result = json_loads(dumps_bytes(public))
    rows = [row for shelf in result.get('sections', []) for row in shelf.get('results', [])]
    await attach_contributor_editor_context(db, viewer, rows, include_background=True)
    return result


async def stream(db, viewer, options, *, refresh=False):
    """On a miss, keep the ranked shelves progressive while Newest finalizes."""
    from core.tracking_editor import attach_contributor_editor_context
    key = identity(options)
    cached = None if refresh else await read_saved(key)
    if cached:
        rows = [row for shelf in cached['sections'] for row in shelf['results']]
        rows.extend(cached['timeline']['results'])
        await attach_contributor_editor_context(db, viewer, rows, include_background=True)
        for index, shelf in enumerate(cached['sections']):
            yield {'index': index, 'section': shelf, 'notice': None,
                   **({'facets': cached['facets']} if index == 0 else {}),
                   **({'timeline': cached['timeline']} if index == 1 else {})}
        return

    services = asyncio.create_task(provider_options(options['media_type'], options['region'], options['key']))
    shelves = [None] * 4
    page = None
    notice = None
    filters = None
    try:
        async for update in browse.iter_browse_sections(db, None, **options, full_newest=True, refresh=refresh):
            index, shelf = update['index'], update['section']
            shelves[index] = shelf
            notice = notice or update.get('notice')
            result = dict(update)
            if 'timeline' in update:
                page = update['timeline']
            # Keep cached rows detached from all mutations by the account overlay.
            if viewer:
                result = copy.deepcopy(update)
                rows = result['section']['results']
                if 'timeline' in result:
                    rows = result['timeline']['results']
                await attach_contributor_editor_context(db, viewer, rows, include_background=True)
                await db.commit()
            if filters is None and (services.done() or all(shelves)):
                filters = await facets(db, options['media_type'], options['region'], await services)
                result['facets'] = filters
            if all(shelves) and page and filters and not filters['notice']:
                await save(key, {'sections': shelves, 'timeline': page, 'notice': notice, 'facets': filters})
            yield result
    finally:
        services.cancel()
        await asyncio.gather(services, return_exceptions=True)
