"""Short-lived public candidate pages. Authorization and local visibility stay live."""
import asyncio
import copy
import hashlib
import json
import os

from core.config import settings
from core.discovery_policy import BROWSE_POLICY_VERSION
from core.mdblist_discovery import feed_identity
from core.release_snapshots import ReleaseSnapshots
from core.tmdb import _TTLCache

TTL = 120
MAX_FLIGHTS = 12


def valid_page(payload):
    return (
        isinstance(payload.get('header'), dict)
        and type(payload['header'].get('ranked_offset')) is int
        and 'lookahead' in payload['header']
        and 'ranked_more' in payload['header']
        and not payload['header'].get('notice')
        and isinstance(payload.get('items'), list)
        and len(payload['items']) <= 24
        and all(isinstance(item, dict) and type(item.get('id')) is int for item in payload['items'])
    )


_pages = _TTLCache(maxsize=64)
_files = ReleaseSnapshots(lambda: settings.data_dir / 'screen-ranked-pages', accept=valid_page, max_age=TTL)
_pending = {}


def enabled():
    override = settings.screen_browse_read_model
    return override if override is not None else os.getenv('PREVIEW_SLOT') == 'beta'


async def ranked_page(media_type, filters, offset, credential, show_anime, loader):
    scope = feed_identity(media_type, filters['sort'], credential)
    options = dict(filters)
    for field in ('genres', 'excluded_genres'):
        options[field] = sorted(options.get(field, ()), key=str)
    # These options only matter to other source adapters.
    for field in ('region', 'cinema_country'):
        options.pop(field, None)
    key = 'ranked', BROWSE_POLICY_VERSION, media_type, json.dumps(options, sort_keys=True), offset, scope, show_anime
    durable = offset == 0 and not any(options.get(field) for field in
                                    ('genres', 'start', 'end', 'status', 'provider', 'min_score'))

    async def build():
        header, items = await loader()
        return header, items, valid_page({'header': header, 'items': items})

    return await candidate_page(key, build, durable=durable)


async def search_page(term, media_type, page, credential, loader):
    scope = hashlib.sha256(credential.encode()).hexdigest()
    key = 'search', media_type, term.strip().lower(), page, scope
    return await candidate_page(key, loader, empty_ttl=15)


async def candidate_page(key, loader, *, durable=False, empty_ttl=TTL):
    if cached := _pages.get(key):
        return cached['header'], cached['items']

    flight_key = asyncio.get_running_loop(), key
    entry = _pending.get(flight_key)
    if entry is None:
        if len(_pending) >= MAX_FLIGHTS:
            header, items, _ = await loader()
            return header, items

        async def run():
            if durable and (saved := await _files.read(key)):
                payload, age = saved
                _pages.set(key, payload, TTL - age)
                return payload['header'], payload['items']
            header, items, complete = await loader()
            if complete:
                payload = {'header': header, 'items': items}
                _pages.set(key, payload, TTL if items else empty_ttl)
                if durable:
                    await _files.write(key, payload)
            return header, items

        pending = asyncio.create_task(run())
        pending.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        entry = _pending[flight_key] = [pending, 0]
    entry[1] += 1
    try:
        return copy.deepcopy(await asyncio.shield(entry[0]))
    finally:
        entry[1] -= 1
        if not entry[1]:
            _pending.pop(flight_key)
            if not entry[0].done():
                entry[0].cancel()
