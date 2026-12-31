"""Independent positions for remote/legacy streams and stateless HMAC keyset cursors for local search."""
import base64
import hashlib
import hmac
import json
import time

from core.config import settings

KEYSET_TTL_SECONDS = 900


class InvalidSearchCursor(ValueError):
    """Raised when a search cursor is malformed, tampered with, or mismatched to query/viewer."""


class ExpiredSearchCursor(InvalidSearchCursor):
    """Raised when a signed search cursor has expired and pagination must restart."""


def screen_search_scope(
    *,
    term: str,
    media_type: str,
    filters: dict,
    show_anime: bool,
    viewer_id: int | None,
    event_view: bool = False,
) -> str:
    """Bind a local search cursor strictly to its query, filters, visibility policy, and viewer."""
    payload = [
        'screen-keyset-v1',
        (term or '').strip(),
        media_type,
        bool(show_anime),
        viewer_id,
        bool(event_view),
        sorted(filters.get('genres') or [], key=str),
        filters.get('start'),
        filters.get('end'),
        filters.get('status') or '',
        filters.get('provider'),
        filters.get('region') or '',
        filters.get('sort') or '',
        int(filters.get('min_runtime') or 0),
        sorted(int(g) for g in (filters.get('excluded_genres') or ())),
        float(filters.get('min_score') or 0),
        int(filters.get('min_votes') or 0),
        float(filters.get('min_popularity') or 0),
        bool(filters.get('audience_curation', True)),
        bool(filters.get('cinema', False)),
    ]
    return hashlib.sha256(json.dumps(payload, separators=(',', ':')).encode()).hexdigest()


def _sign_keyset(body: str, scope_digest: str) -> str:
    return hmac.new(
        settings.secret_key.encode(),
        f'{body}|{scope_digest}'.encode(),
        hashlib.sha256,
    ).hexdigest()[:32]


def encode_keyset_cursor(
    scope_digest: str,
    key: tuple[int, int, int, int],
    *,
    ttl_seconds: int = KEYSET_TTL_SECONDS,
    now: float | None = None,
) -> str:
    """Encode a compact (<160 char), stateless, HMAC-signed keyset cursor."""
    current = time.time() if now is None else now
    expires = int(current) + int(ttl_seconds)
    r, p, v, tid = key
    raw = json.dumps(['k', int(r), int(p), int(v), int(tid), expires], separators=(',', ':')).encode()
    body = base64.urlsafe_b64encode(raw).decode().rstrip('=')
    sig = _sign_keyset(body, scope_digest)
    return f'{body}.{sig}'


def decode_search_cursor(value, *, now: float | None = None):
    if not value:
        return None
    if isinstance(value, str) and value.startswith('sk:'):
        if len(value) > 220:
            raise InvalidSearchCursor('Invalid search cursor')
        return ('screen_deep', value)
    if '.' in value:
        try:
            if len(value) > 160:
                raise InvalidSearchCursor('Invalid search cursor')
            body, sig = value.split('.', 1)
            if len(sig) != 32 or any(ch not in '0123456789abcdef' for ch in sig):
                raise InvalidSearchCursor('Invalid search cursor')
            parsed = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
            if not isinstance(parsed, list) or len(parsed) != 6 or parsed[0] != 'k':
                raise InvalidSearchCursor('Invalid search cursor')
            r, p, v, tid, exp = parsed[1:]
            if any(type(x) is not int for x in (r, p, v, tid, exp)):
                raise InvalidSearchCursor('Invalid search cursor')
        except InvalidSearchCursor:
            raise
        except (ValueError, TypeError, UnicodeError) as error:
            raise InvalidSearchCursor('Invalid search cursor') from error
        current = time.time() if now is None else now
        if exp <= current:
            raise ExpiredSearchCursor('Search cursor expired')
        if exp > current + 86400:
            raise InvalidSearchCursor('Invalid search cursor')
        return ('keyset', body, sig, (r, p, v, tid), exp)
    try:
        positions = json.loads(base64.urlsafe_b64decode(value + '=' * (-len(value) % 4)))
        if not isinstance(positions, list) or len(positions) != 3:
            raise ValueError
        remote, local, feed = positions
        if any(type(position) is not int for position in positions) or not 1 <= remote <= 501 or not -1 <= local <= 10000000 or not -1 <= feed <= 10000000:
            raise ValueError
        return remote, local, feed
    except (ValueError, TypeError, UnicodeError) as error:
        raise InvalidSearchCursor('Invalid search cursor') from error


def verify_keyset_cursor(decoded, scope_digest: str, *, now: float | None = None) -> tuple[int, int, int, int]:
    """Verify HMAC signature against current query/filter/visibility/viewer scope and expiry."""
    if not isinstance(decoded, tuple) or len(decoded) != 5 or decoded[0] != 'keyset':
        raise InvalidSearchCursor('Invalid search cursor')
    _, body, sig, key_tuple, exp = decoded
    current = time.time() if now is None else now
    if exp <= current:
        raise ExpiredSearchCursor('Search cursor expired')
    expected = _sign_keyset(body, scope_digest)
    if not hmac.compare_digest(sig, expected):
        raise InvalidSearchCursor('Invalid search cursor')
    return key_tuple


def encode_search_cursor(remote, local, feed):
    return base64.urlsafe_b64encode(json.dumps([remote, local, feed], separators=(',', ':')).encode()).decode().rstrip('=')
