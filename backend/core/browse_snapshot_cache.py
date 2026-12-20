"""Prepared public Browse payloads with a viewer overlay applied at read time."""

import asyncio
import copy
import hashlib
import json

from core.config import settings
from core.discovery_policy import BROWSE_POLICY_VERSION
from core.release_snapshots import ReleaseSnapshots
from core.tmdb import _TTLCache

TTL = 60 * 60
MAX_AGE = 6 * 60 * 60


def valid_payload(payload):
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get('results'), list):
        return isinstance(payload.get('page'), int) and all(isinstance(row, dict) for row in payload['results'])
    sections = payload.get('sections')
    return (isinstance(sections, list) and len(sections) == 4
            and all(isinstance(section, dict) and isinstance(section.get('results'), list)
                    for section in sections))


_memory = _TTLCache(maxsize=64)
_files = ReleaseSnapshots(lambda: settings.data_dir / 'browse-snapshots', accept=valid_payload, max_age=MAX_AGE)
_pending = {}


def identity(*, media_type, filters, show_anime, key, mdblist_key=None, timeline=False):
    """Return a stable key without persisting provider credentials."""
    defaults = {
        'genres': [], 'start': None, 'end': None, 'status': '', 'provider': None,
        'region': 'US', 'sort': 'popular', 'min_score': 0, 'min_runtime': 0,
        'excluded_genres': [], 'min_votes': 0, 'min_popularity': 0,
        'require_release': False, 'require_poster': False, 'unfiltered': False,
        'audience_curation': True, 'include_returning': True,
        'include_rereleases': False, 'cinema': False, 'cinema_country': None,
    }
    options = {name: filters.get(name, default) for name, default in defaults.items()}
    for field in ('genres', 'excluded_genres'):
        options[field] = sorted(options.get(field, ()), key=str)
    options['policy'] = BROWSE_POLICY_VERSION
    options['timeline'] = bool(timeline)
    options['tmdb'] = hashlib.sha256((key or '').encode()).hexdigest()
    options['mdblist'] = hashlib.sha256((mdblist_key or '').encode()).hexdigest()
    return ('browse', media_type, bool(show_anime), json.dumps(options, sort_keys=True, default=str))


async def get_or_build(cache_key, loader):
    cached = _memory.get(cache_key)
    if cached is not None:
        return cached
    saved = await read_saved(cache_key)
    if saved:
        return saved

    task = warm(cache_key, loader)
    return copy.deepcopy(await asyncio.shield(task))


async def read_saved(cache_key):
    cached = _memory.get(cache_key)
    if cached is not None:
        return cached
    saved = await _files.read(cache_key)
    if not saved:
        return None
    payload, age = saved
    _memory.set(cache_key, payload, max(1, TTL - age))
    return copy.deepcopy(payload)


def warm(cache_key, loader):
    flight_key = asyncio.get_running_loop(), cache_key
    entry = _pending.get(flight_key)
    if entry is None:
        async def run():
            payload = await loader()
            if valid_payload(payload):
                _memory.set(cache_key, payload, TTL)
                await _files.write(cache_key, payload)
            return payload
        task = asyncio.create_task(run())
        entry = _pending[flight_key] = task
        task.add_done_callback(lambda done: _pending.pop(flight_key, None)
                               if _pending.get(flight_key) is done else None)
    return entry
