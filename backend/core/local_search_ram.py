"""Viewer-neutral compressed RAM cache for local PostgreSQL search & browse feeds.

Caches strictly public, viewer-independent search candidates BEFORE any private
list/rating overlay is applied. All discovery policy and filter inputs are
encoded in the key so curated, floors-off, and unfiltered views never collide.
Disabled completely when ``ANYLIST_RAM_BUDGET_MB < 64``.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable
from weakref import WeakKeyDictionary

from core.ram_budget import budget_manager
from core.read_model_ram import db_scope
from core.tmdb import _TTLCache

HIT_TTL_SECONDS = 600.0
EMPTY_TTL_SECONDS = 30.0

_search_cache = _TTLCache(
    maxsize=0,
    compressed_json=True,
    max_bytes=0,
    budget_name="local_search",
)

_inflight_by_loop: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, asyncio.Future]] = WeakKeyDictionary()


def enabled(db: Any = None) -> bool:
    if not (_search_cache.enabled and budget_manager.is_enabled("local_search")):
        return False
    if db is not None:
        fn = getattr(db, "in_nested_transaction", None)
        try:
            if callable(fn) and fn():
                return False
        except Exception:
            pass
    return True


def _freeze(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))


def make_key(db: Any, domain: str, *parts: Any) -> tuple | None:
    if not enabled(db):
        return None
    scope = db_scope(db)
    if scope is None:
        return None
    normalized = tuple(
        _freeze(part) if isinstance(part, (dict, list, set)) else part
        for part in parts
    )
    return (scope, domain, *normalized)


def get(key: tuple | None) -> Any:
    if key is None or not _search_cache.enabled:
        return None
    return _search_cache.get(key)


def set_result(key: tuple | None, value: Any, *, is_empty: bool = False) -> None:
    if key is None or not _search_cache.enabled:
        return
    try:
        _search_cache.set(key, value, EMPTY_TTL_SECONDS if is_empty else HIT_TTL_SECONDS)
    except (TypeError, ValueError):
        return


async def get_or_build(
    key: tuple | None,
    builder: Callable[[], Awaitable[Any]],
    *,
    is_empty_fn: Callable[[Any], bool] | None = None,
    should_cache_fn: Callable[[Any], bool] | None = None,
) -> Any:
    """Return cached value or coalesce concurrent misses on ``key`` into one build."""
    if key is None:
        return await builder()
    cached = get(key)
    if cached is not None:
        return cached
    if not _search_cache.enabled:
        return await builder()

    loop = asyncio.get_running_loop()
    flights = _inflight_by_loop.setdefault(loop, {})
    existing = flights.get(key)
    if existing is not None:
        return await asyncio.shield(existing)

    future = loop.create_future()
    flights[key] = future
    try:
        cached = get(key)
        if cached is not None:
            if not future.done():
                future.set_result(cached)
            return cached
        value = await builder()
        if should_cache_fn is None or should_cache_fn(value):
            is_empty = is_empty_fn(value) if is_empty_fn is not None else not value
            set_result(key, value, is_empty=is_empty)
        if not future.done():
            future.set_result(value)
        return value
    except BaseException as exc:
        if not future.done():
            future.set_exception(exc)
            # Mark exception retrieved so unawaited futures do not emit warnings.
            future.exception()
        raise
    finally:
        if flights.get(key) is future:
            flights.pop(key, None)


def invalidate_matching(predicate: Callable[[tuple], bool]) -> int:
    """Evict all cached entries whose key satisfies ``predicate``."""
    if not _search_cache._store:
        return 0
    removed = 0
    for key in list(_search_cache._store.keys()):
        if predicate(key):
            if _search_cache.delete(key):
                removed += 1
    return removed


def clear() -> None:
    _search_cache.clear()
