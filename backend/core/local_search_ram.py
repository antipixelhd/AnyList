"""Viewer-neutral compressed RAM cache for local PostgreSQL search & browse feeds.

Caches strictly public, viewer-independent search candidates BEFORE any private
list/rating overlay is applied. All discovery policy and filter inputs are
encoded in the key so curated, floors-off, and unfiltered views never collide.
Disabled completely when ``ANYLIST_RAM_BUDGET_MB < 64``.
"""
from __future__ import annotations

import json
from typing import Any

from core.ram_budget import budget_manager
from core.read_model_ram import db_scope
from core.tmdb import _TTLCache

HIT_TTL_SECONDS = 180.0
EMPTY_TTL_SECONDS = 30.0

_search_cache = _TTLCache(
    maxsize=0,
    compressed_json=True,
    max_bytes=0,
    budget_name="local_search",
)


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


def clear() -> None:
    _search_cache.clear()
