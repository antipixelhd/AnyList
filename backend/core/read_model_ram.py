"""Compressed RAM-resident layer for transactional read models and stats snapshots.

Preserves exact MVCC / read-after-write consistency:
- Immutable documents (versioned ``game_browse_feed`` page variants and
  ``UserStatsSnapshot`` generations) are served directly from compressed RAM
  with zero payload SQL.
- Scheduled public ``game_browse_feed`` manifests/sections use a short 30 s
  freshness window (invalidated immediately on local ``publish()``).
- Mutable ``read_model_documents`` support TWO consistency tiers:
  1. **Zero-SQL push-invalidated mode**: when ``LISTEN anylist_rm_inval`` is
     actively connected for this DB scope and the entry was cached strictly
     *after* the listener became ready, warm hits skip even the 16-byte PK
     revision query (0 SQL!). Any Postgres ``UPDATE``/``DELETE`` on
     ``read_model_documents`` delivers a commit-time ``NOTIFY`` that evicts the
     key immediately across all processes.
  2. **Revision-checked fallback**: whenever the listener is disconnected,
     reconnecting, or disabled (e.g. unit tests), every warm hit validates
     ``(revision, stale)`` via a tiny 16-byte PK lookup (zero TOAST/JSONB read).
- Disabled completely when ``ANYLIST_RAM_BUDGET_MB < 64`` (legacy mode ``0``).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from core.ram_budget import budget_manager
from core.tmdb import _TTLCache

log = logging.getLogger(__name__)

RM_NOTIFY_CHANNEL = "anylist_rm_inval"
_LISTENER_KEEPALIVE_SECONDS = 60

# Long residence TTL for revision/push-validated documents; LRU byte eviction
# handles memory pressure while push NOTIFY / revision checks guarantee freshness.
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

# Authenticated request cache.  This cache is deliberately separate from the
# public read-model documents and is usable with any positive RAM budget.  A
# hit is permitted only while the PostgreSQL invalidation listener is healthy
# and only for entries written after that listener became ready.  A listener
# failure therefore has the same fail-safe semantics as the read-model cache.
_AUTH_USER_CACHE_MAX = 2048
_auth_user_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}

# Per-db_scope monotonic timestamp when LISTEN anylist_rm_inval became active.
_listener_connected_at: dict[str, float] = {}
_listener_stats: dict[str, Any] = {
    "connected": False,
    "connect_count": 0,
    "disconnect_count": 0,
    "push_invalidations": 0,
    "wildcard_invalidations": 0,
    "zero_sql_hits": 0,
}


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


def scope_from_url(url_obj: Any) -> str:
    return f"{url_obj.drivername}://{url_obj.host}:{url_obj.port}/{url_obj.database}"


def enabled() -> bool:
    return _doc_cache.enabled and budget_manager.is_enabled("read_models")


def stats_enabled() -> bool:
    return _stats_cache.enabled and budget_manager.is_enabled("stats_overviews")


def auth_cache_enabled() -> bool:
    """Enable auth snapshots only when the operator allocated RAM explicitly."""
    return budget_manager.budget_mb > 0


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


def mark_listener_connected(scope: str, *, connected_at: float | None = None) -> None:
    """Activate zero-SQL push mode for ``scope`` after flushing any pre-listen entries."""
    _doc_cache.clear()
    _auth_user_cache.clear()
    _listener_connected_at[scope] = time.monotonic() if connected_at is None else connected_at
    _listener_stats["connected"] = True
    _listener_stats["connect_count"] += 1


def _evict_derived_search_caches(
    scope: str | None = None,
    *,
    title_ids: set[int] | None = None,
    game_ids: set[int] | None = None,
    clear_games: bool = False,
    clear_people: bool = False,
    clear_studios: bool = False,
    clear_all_derived: bool = False,
) -> None:
    try:
        from core import local_search_ram
    except Exception:
        return
    if clear_all_derived:
        local_search_ram.invalidate_matching(
            lambda key: len(key) >= 2
            and (scope is None or key[0] == scope)
            and key[1] in (
                "public_title_detail",
                "public_game_detail",
                "public_person_inputs",
                "public_studio_inputs",
                "game_browse_projected",
            )
        )
        return
    if title_ids:
        local_search_ram.invalidate_matching(
            lambda key: len(key) >= 3
            and (scope is None or key[0] == scope)
            and key[1] == "public_title_detail"
            and key[2] in title_ids
        )
    if game_ids:
        local_search_ram.invalidate_matching(
            lambda key: len(key) >= 3
            and (scope is None or key[0] == scope)
            and key[1] == "public_game_detail"
            and key[2] in game_ids
        )
    if clear_games:
        local_search_ram.invalidate_matching(
            lambda key: len(key) >= 2
            and (scope is None or key[0] == scope)
            and key[1] in ("game_browse_projected", "public_game_detail")
        )
    if clear_people:
        local_search_ram.invalidate_matching(
            lambda key: len(key) >= 2
            and (scope is None or key[0] == scope)
            and key[1] == "public_person_inputs"
        )
    if clear_studios:
        local_search_ram.invalidate_matching(
            lambda key: len(key) >= 2
            and (scope is None or key[0] == scope)
            and key[1] == "public_studio_inputs"
        )


def mark_listener_disconnected(scope: str) -> None:
    """Disable zero-SQL push mode and clear cached docs so readers fall back safely."""
    _listener_connected_at.pop(scope, None)
    _doc_cache.clear()
    _auth_user_cache.clear()
    _evict_derived_search_caches(scope, clear_all_derived=True)
    _listener_stats["connected"] = bool(_listener_connected_at)
    _listener_stats["disconnect_count"] += 1


def apply_invalidation_payload(scope: str, payload: str | None) -> int:
    """Process a PostgreSQL NOTIFY payload from ``anylist_rm_inval``."""
    if not payload:
        return 0
    auth_removed = 0
    auth_lines = []
    for line in payload.splitlines():
        if line.startswith("auth|"):
            auth_lines.append(line)
    for line in auth_lines:
        parts = line.split("|", 1)
        if len(parts) == 2 and parts[1].isdigit():
            auth_removed += invalidate_auth_user(scope, int(parts[1]))
    if auth_lines:
        payload = "\n".join(line for line in payload.splitlines() if not line.startswith("auth|"))
        if not payload:
            return auth_removed
    if payload == "*":
        count = len(_doc_cache)
        _doc_cache.clear()
        _auth_user_cache.clear()
        _evict_derived_search_caches(scope, clear_all_derived=True)
        _listener_stats["wildcard_invalidations"] += 1
        return count
    removed = 0
    title_ids: set[int] = set()
    game_ids: set[int] = set()
    clear_games = False
    clear_people = False
    clear_studios = False
    for line in payload.splitlines():
        parts = line.split("|")
        if line.startswith(("grant|", "user|")):
            # Device-grant and viewer-state changes do not identify a shared
            # read-model document.  Paired auth notifications evict the account
            # snapshot below, while these events must never trigger a wildcard clear.
            continue
        if len(parts) != 4 or not parts[3].isdigit():
            continue
        ns, ident, variant, ver = parts[0], parts[1], parts[2], int(parts[3])
        if ns in ("movie_detail", "series_detail", "screen_related", "series_release", "series_season") and ident.isdigit():
            title_ids.add(int(ident))
        elif ns in ("game_detail", "game_related") and ident.isdigit():
            game_ids.add(int(ident))
            if ns == "game_detail":
                clear_games = True
        elif ns == "game_browse_feed":
            clear_games = True
        elif ns == "screen_contributor":
            clear_people = True
        elif ns == "screen_studio":
            clear_studios = True
        if _doc_cache.delete(_doc_key(scope, ns, ident, variant, ver)):
            removed += 1
        _listener_stats["push_invalidations"] += 1
    if title_ids or game_ids or clear_games or clear_people or clear_studios:
        _evict_derived_search_caches(
            scope,
            title_ids=title_ids or None,
            game_ids=game_ids or None,
            clear_games=clear_games,
            clear_people=clear_people,
            clear_studios=clear_studios,
        )
    return removed


def _auth_key(scope: str, user_id: int) -> tuple[str, int]:
    return scope, int(user_id)


def _snapshot_auth_user(user: Any) -> dict[str, Any]:
    """Copy only scalar ORM state so cached objects never retain a Session."""
    from sqlalchemy import inspect

    user_values = {
        attr.key: getattr(user, attr.key)
        for attr in inspect(user).mapper.column_attrs
    }
    profile = getattr(user, "profile", None)
    profile_values = None
    if profile is not None:
        profile_values = {
            attr.key: getattr(profile, attr.key)
            for attr in inspect(profile).mapper.column_attrs
        }
    return {"user": user_values, "profile": profile_values, "cached_at": time.monotonic()}


def _auth_user_from_snapshot(snapshot: dict[str, Any]) -> Any:
    from models.profile import UserProfileData
    from models.users import User

    user = User(**snapshot["user"])
    if snapshot.get("profile") is not None:
        user.profile = UserProfileData(**snapshot["profile"])
    return user


def get_auth_user(db: Any, user_id: int, session_version: int | None = None) -> Any | None:
    """Return a listener-validated detached user snapshot, if one is warm."""
    if not auth_cache_enabled() or _in_nested_tx(db):
        return None
    scope = db_scope(db)
    connected_at = _listener_connected_at.get(scope) if scope else None
    if connected_at is None:
        return None
    entry = _auth_user_cache.get(_auth_key(scope, user_id))
    if entry is None or entry[0] <= connected_at:
        return None
    values = entry[1]
    if session_version is not None and values["user"].get("session_version", 0) != session_version:
        return None
    return _auth_user_from_snapshot(values)


def put_auth_user(db: Any, user: Any) -> None:
    if not auth_cache_enabled() or _in_nested_tx(db):
        return
    scope = db_scope(db)
    if scope is None or scope not in _listener_connected_at:
        return
    if len(_auth_user_cache) >= _AUTH_USER_CACHE_MAX:
        oldest = min(_auth_user_cache, key=lambda key: _auth_user_cache[key][0])
        _auth_user_cache.pop(oldest, None)
    snapshot = _snapshot_auth_user(user)
    _auth_user_cache[_auth_key(scope, user.id)] = (snapshot["cached_at"], snapshot)


def invalidate_auth_user(scope: str | None, user_id: int) -> int:
    """Evict one account locally. ``scope=None`` evicts it in every DB scope."""
    if scope is None:
        keys = [key for key in _auth_user_cache if key[1] == int(user_id)]
    else:
        keys = [_auth_key(scope, user_id)]
    removed = 0
    for key in keys:
        if _auth_user_cache.pop(key, None) is not None:
            removed += 1
    return removed


def listener_status() -> dict[str, Any]:
    return dict(_listener_stats)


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


def get_push_fresh_document(
    db: Any,
    namespace: str,
    identity: str,
    variant: str,
    schema_version: int,
) -> tuple[Any, int, bool] | None:
    """Return ``(payload, revision, stale)`` with 0 SQL when LISTEN push is live."""
    if not enabled() or _in_nested_tx(db):
        return None
    scope = db_scope(db)
    if scope is None:
        return None
    connected_at = _listener_connected_at.get(scope)
    if connected_at is None:
        return None
    entry = _doc_cache.get(_doc_key(scope, namespace, identity, variant, schema_version))
    if entry is None:
        return None
    if float(entry.get("cached_at", 0.0)) <= connected_at:
        return None
    _listener_stats["zero_sql_hits"] += 1
    return entry["payload"], int(entry["revision"]), bool(entry.get("stale", False))


def get_fast_document(
    db: Any,
    namespace: str,
    identity: str,
    variant: str,
    schema_version: int,
) -> tuple[Any, int, bool] | None:
    """Return ``(payload, revision, stale)`` without hitting Postgres when safe."""
    push_hit = get_push_fresh_document(db, namespace, identity, variant, schema_version)
    if push_hit is not None:
        return push_hit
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
    _auth_user_cache.clear()
    _evict_derived_search_caches(clear_all_derived=True)


async def listen_loop() -> None:
    """Maintain one lightweight AUTOCOMMIT LISTEN connection for instant RAM invalidation."""
    from core.config import settings

    if not enabled() and not auth_cache_enabled():
        while True:
            await asyncio.sleep(3600)

    engine = create_async_engine(
        settings.db_url,
        poolclass=NullPool,
        isolation_level="AUTOCOMMIT",
        connect_args={"timeout": 5, "server_settings": {"application_name": "anylist-rm-inval"}},
    )
    scope = scope_from_url(engine.url)
    ping = text("SELECT 1")
    try:
        while True:
            if not enabled():
                await asyncio.sleep(30)
                continue
            try:
                async with engine.connect() as conn:
                    raw = await conn.get_raw_connection()
                    driver_conn = getattr(raw, "driver_connection", None)
                    if driver_conn is None or not hasattr(driver_conn, "add_listener"):
                        await asyncio.sleep(60)
                        continue

                    def _on_notify(_conn, _pid, _channel, payload):
                        apply_invalidation_payload(scope, payload)

                    await driver_conn.add_listener(RM_NOTIFY_CHANNEL, _on_notify)
                    mark_listener_connected(scope)
                    try:
                        while True:
                            await asyncio.sleep(_LISTENER_KEEPALIVE_SECONDS)
                            async with asyncio.timeout(5):
                                await conn.scalar(ping)
                    finally:
                        mark_listener_disconnected(scope)
                        try:
                            await driver_conn.remove_listener(RM_NOTIFY_CHANNEL, _on_notify)
                        except Exception:
                            pass
            except asyncio.CancelledError:
                raise
            except (DBAPIError, OSError, TimeoutError):
                log.debug("Read-model RAM invalidation listener reconnecting")
            await asyncio.sleep(5)
    finally:
        mark_listener_disconnected(scope)
        await engine.dispose()
