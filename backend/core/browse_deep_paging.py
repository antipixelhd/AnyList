"""Universal stateless keyset cursors and singleflight RAM LRU for deep local browse.

Used across Games, Movies, and Series once a viewer scrolls past the prepared
or provider-bounded head of a feed. Public rows are cached in `local_search_ram`
with singleflight coalescing; viewer tracking state is always overlaid live.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Awaitable, Callable, Sequence

from sqlalchemy import and_, or_

from core.config import settings

DEEP_CURSOR_TTL_SECONDS = 7200
DEEP_PAGE_RAM_TTL_SECONDS = 300


class DeepCursorError(ValueError):
    """Base error for malformed or expired deep browse keyset cursors."""


class DeepCursorInvalid(DeepCursorError):
    """Raised when a deep browse cursor is malformed or bound to a different query."""


class DeepCursorExpired(DeepCursorError):
    """Raised when a deep browse cursor has expired."""


def is_deep_cursor(value: str | None, prefix: str) -> bool:
    return isinstance(value, str) and value.startswith(f'{prefix}:')


def deep_scope(prefix: str, payload: Any) -> str:
    raw = json.dumps([prefix, payload], sort_keys=True, separators=(',', ':'), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def _sign(prefix: str, body: str, scope: str) -> str:
    return hmac.new(
        settings.secret_key.encode(),
        f'{prefix}|{body}|{scope}'.encode(),
        hashlib.sha256,
    ).hexdigest()[:24]


def encode_deep_cursor(
    prefix: str,
    scope: str,
    values: Sequence[Any],
    entity_id: int,
    *,
    ttl_seconds: int = DEEP_CURSOR_TTL_SECONDS,
    now: float | None = None,
) -> str:
    current = time.time() if now is None else now
    expires = int(current) + int(ttl_seconds)
    raw = json.dumps([list(values), int(entity_id), expires], separators=(',', ':')).encode()
    body = base64.urlsafe_b64encode(raw).decode().rstrip('=')
    sig = _sign(prefix, body, scope)
    return f'{prefix}:{body}.{sig}'


def decode_deep_cursor(
    value: str | None,
    prefix: str,
    scope: str,
    *,
    now: float | None = None,
) -> tuple[list[Any], int] | None:
    if not is_deep_cursor(value, prefix):
        return None
    assert value is not None
    if len(value) > 220:
        raise DeepCursorInvalid('Invalid browse cursor')
    rest = value[len(prefix) + 1:]
    if '.' not in rest:
        raise DeepCursorInvalid('Invalid browse cursor')
    body, sig = rest.rsplit('.', 1)
    if len(sig) != 24 or any(ch not in '0123456789abcdef' for ch in sig):
        raise DeepCursorInvalid('Invalid browse cursor')
    expected = _sign(prefix, body, scope)
    if not hmac.compare_digest(sig, expected):
        raise DeepCursorInvalid('Invalid browse cursor')
    try:
        parsed = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        if not isinstance(parsed, list) or len(parsed) != 3:
            raise ValueError
        values, entity_id, expires = parsed
        if not isinstance(values, list) or type(entity_id) is not int or type(expires) is not int:
            raise ValueError
        if entity_id < 0:
            raise ValueError
    except (ValueError, TypeError, UnicodeError) as exc:
        raise DeepCursorInvalid('Invalid browse cursor') from exc
    current = time.time() if now is None else now
    if expires <= current:
        raise DeepCursorExpired('Browse cursor expired')
    if expires > current + 86400:
        raise DeepCursorInvalid('Invalid browse cursor')
    return values, entity_id


def keyset_predicate(specs: Sequence[tuple[Any, Any, str]]):
    """Build a lexicographic keyset WHERE predicate for mixed asc/desc sorts.

    Each spec is ``(column_expr, cursor_value, direction)`` where ``direction``
    is ``'asc'`` or ``'desc'``.
    """
    branches = []
    prefix_eq = []
    for col, val, direction in specs:
        if val is None:
            # NULLS LAST: once we are in the NULL tail, only tie-break columns advance.
            prefix_eq.append(col.is_(None))
            continue
        if direction == 'desc':
            cmp_expr = or_(col < val, col.is_(None))
        else:
            cmp_expr = col > val
        branches.append(and_(*prefix_eq, cmp_expr) if prefix_eq else cmp_expr)
        prefix_eq.append(col == val)
    return or_(*branches) if branches else None


async def cached_deep_page(
    db_or_sessions: Any,
    cache_kind: str,
    cache_key_parts: Sequence[Any],
    builder: Callable[[], Awaitable[dict]],
    *,
    ttl: int = DEEP_PAGE_RAM_TTL_SECONDS,
) -> dict:
    """Serve a public deep-browse page via `local_search_ram` singleflight + LRU."""
    from core import local_search_ram

    if not local_search_ram.enabled():
        return await builder()
    ram_key = local_search_ram.make_key(db_or_sessions, cache_kind, *cache_key_parts)
    if ram_key is None:
        return await builder()
    return await local_search_ram.get_or_build(ram_key, builder, ttl=ttl)
