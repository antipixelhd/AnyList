"""Compressed RAM-resident layer for transactional read models and stats snapshots.

Preserves exact MVCC / read-after-write consistency:
- Immutable documents (versioned ``game_browse_feed`` page variants and
  ``UserStatsSnapshot`` generations) are served directly from compressed RAM
  with zero payload SQL.
- Scheduled public ``game_browse_feed`` manifests/sections use a short 30 s
  freshness window (invalidated immediately on local ``publish()``).
- All mutable ``read_model_documents`` verify ``(revision, stale)`` via a tiny
  primary-key index lookup (~16 bytes, zero TOAST/JSONB transfer) before
  serving the compressed payload from RAM.
- Disabled completely when ``ANYLIST_RAM_BUDGET_MB < 64`` (legacy mode ``0``).
"""
from __future__ import annotations

import time
from typing import Any

from core.ram_budget import budget_manager
from core.tmdb import _TTLCache

# Long residence TTL for revision-checked documents; correctness comes from the
# live revision check, while LRU byte eviction handles memory pressure.
_DOC_TTL = 6 * 3600.0
_STATS_TTL = 6 * 3600.0
# Short zero-SQL window for scheduled public game_browse_feed manifests/sections.
_GAME_BROWSE_MANIFEST_FAST_TTL = 30.0

_doc_cache = _TTLCache(
    maxsize=0,
    compressed_json=True,
    max_bytes=0,
    budget_name="read_models",
)
_stats_cache = _TTLCache(
    maxsize=0,
    compressed_json=True,
    max_bytes=0,
    budget_name="stats_overviews",
)


def db_scope(db: Any) -> str | None:
    if db is None:
        return None
    bind = getattr(db, "bind", None) or getattr(db, "engine", None)
    if bind is None and hasattr(db, "kw") and isinstance(db.kw, dict):
        bind = db.kw.get("bind")
    if bind is None:
        return None
    url = getattr(bind, "url", None)
    if url is not None:
        return f"{url.drivername}://{url.host}:{url.port}/{url.database}"
    return f"bind:{id(bind)}"


def enabled() -> bool:
    return _doc_cache.enabled and budget_manager.is_enabled("read_models")


def stats_enabled() -> bool:
    return _stats_cache.enabled and budget_manager.is_enabled("stats_overviews")


def _in_nested_tx(db: Any) -> bool:
    fn = getattr(db, "in_nested_transaction", None)
    try:
        return bool(fn()) if callable(fn) else False
    except Exception:
        return False


def _doc_key(scope: str, namespace: str, identity: str, variant: str, schema_version: int) -> tuple:
    return (scope, namespace, identity, variant, int(schema_version))


def is_immutable_document(namespace: str, variant: str) -> bool:
    return namespace == "game_browse_feed" and isinstance(variant, str) and variant.startswith("g:")


def is_short_ttl_public_document(namespace: str, variant: str) -> bool:
    return namespace == "game_browse_feed" and variant == "manifest"


def get_document_entry(
    db: Any,
    namespace: str,
    identity: str,
    variant: str,
    schema_version: int,
) -> dict | None:
    """Return cached entry ``{'revision': int, 'stale': bool, 'cached_at': float, 'payload': ...}``."""
    if not enabled() or _in_nested_tx(db):
        return None
    scope = db_scope(db)
    if scope is None:
        return None
    return _doc_cache.get(_doc_key(scope, namespace, identity, variant, schema_version))


def get_fast_document(
    db: Any,
    namespace: str,
    identity: str,
    variant: str,
    schema_version: int,
) -> tuple[Any, int, bool] | None:
    """Return ``(payload, revision, stale)`` without hitting Postgres when safe."""
    if not (is_immutable_document(namespace, variant) or is_short_ttl_public_document(namespace, variant)):
        return None
    entry = get_document_entry(db, namespace, identity, variant, schema_version)
    if entry is None:
        return None
    if is_immutable_document(namespace, variant):
        return entry["payload"], int(entry["revision"]), bool(entry.get("stale", False))
    cached_at = float(entry.get("cached_at", 0.0))
    if time.monotonic() - cached_at <= _GAME_BROWSE_MANIFEST_FAST_TTL:
        return entry["payload"], int(entry["revision"]), bool(entry.get("stale", False))
    return None


def put_document(
    db: Any,
    namespace: str,
    identity: str,
    variant: str,
    schema_version: int,
    *,
    payload: Any,
    revision: int,
    stale: bool = False,
) -> None:
    if not enabled() or _in_nested_tx(db):
        return
    scope = db_scope(db)
    if scope is None:
        return
    try:
        _doc_cache.set(
            _doc_key(scope, namespace, identity, variant, schema_version),
            {
                "revision": int(revision),
                "stale": bool(stale),
                "cached_at": time.monotonic(),
                "payload": payload,
            },
            _DOC_TTL,
        )
    except (TypeError, ValueError):
        # Non-JSON-serializable payloads simply bypass the compressed RAM layer.
        return


def invalidate_document(
    db: Any,
    namespace: str,
    identity: str,
    variant: str,
    schema_version: int,
) -> None:
    scope = db_scope(db)
    if scope is None:
        return
    _doc_cache.delete(_doc_key(scope, namespace, identity, variant, schema_version))


def get_stats_overview(db: Any, user_id: int, generation: int, media_type: str) -> tuple[bool, Any]:
    """Return ``(hit, overview_payload)`` for an immutable UserStatsSnapshot generation."""
    if not stats_enabled() or _in_nested_tx(db):
        return False, None
    scope = db_scope(db)
    if scope is None:
        return False, None
    entry = _stats_cache.get((scope, int(user_id), int(generation), str(media_type)))
    if entry is None:
        return False, None
    return True, entry.get("overview")


def put_stats_overview(db: Any, user_id: int, generation: int, media_type: str, overview: Any) -> None:
    if not stats_enabled() or _in_nested_tx(db):
        return
    scope = db_scope(db)
    if scope is None:
        return
    try:
        _stats_cache.set(
            (scope, int(user_id), int(generation), str(media_type)),
            {"overview": overview},
            _STATS_TTL,
        )
    except (TypeError, ValueError):
        return


def clear() -> None:
    _doc_cache.clear()
    _stats_cache.clear()
