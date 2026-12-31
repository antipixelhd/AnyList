import asyncio
import hashlib
import inspect
import logging
import os
import secrets
import string
import threading
from contextlib import contextmanager
from collections import OrderedDict
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timezone
from time import monotonic
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator

import httpx
from core.url_validator import service_async_client

from core.config import settings
from core.nuvio_settings import SETTINGS_ADAPTERS, TVSettings, content_key, next_up_seeds


DEFAULT_URL = "https://api.nuvio.tv"
DEFAULT_APP_ANON_KEY = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
_PAGE_SIZE = 500
_ORIGIN_CLIENT_ID_FILE = "anylist_nuvio_sync_client_id"
_ORIGIN_CLIENT_ID_PREFIX = "anylist-"
_ORIGIN_CLIENT_ID_LENGTH = 32
_ORIGIN_CLIENT_ID_ALPHABET = string.ascii_lowercase + string.digits
_ORIGIN_CLIENT_ID_MUTATION_RPCS = frozenset({
    "sync_push_watched_items",
    "sync_delete_watched_items",
    "sync_push_watch_progress",
    "sync_delete_watch_progress",
    "sync_push_profile_settings_blob",
})
_origin_client_id: str | None = None
_origin_client_id_lock = threading.Lock()
logger = logging.getLogger(__name__)

# _rpc retries a transient network/timeout failure this many times (so up to
# 1 + _RPC_MAX_RETRIES attempts total) before giving up, with a short delay
# between each - Nuvio's cloud API occasionally times out under load (#389),
# and previously that turned into an immediate, hard sync-job failure.
_RPC_MAX_RETRIES = 2
_RPC_RETRY_DELAYS = (0.5, 1.5)
_RPC_RETRYABLE_EXCEPTIONS = (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)


class NuvioAPIError(RuntimeError):
    pass


def _is_valid_origin_client_id(value: str) -> bool:
    return (
        16 <= len(value) <= 96
        and all(char.isascii() and (char.isalnum() or char in "-_") for char in value)
    )


@contextmanager
def _origin_client_identity_file_lock(lock_file: Path) -> Iterator[None]:
    """Serialize identity-file reads and repairs across backend workers."""
    with lock_file.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _get_origin_client_id() -> str:
    """Return this AnyList installation's stable Nuvio mutation identity.

    The file lives under DATA_DIR, which is already mounted as persistent app
    storage in the production container. A file lock keeps simultaneous
    workers from choosing different IDs on first use or while repairing it.
    """
    global _origin_client_id
    with _origin_client_id_lock:
        if _origin_client_id is not None:
            return _origin_client_id

        try:
            identity_file = Path(settings.data_dir) / _ORIGIN_CLIENT_ID_FILE
            identity_file.parent.mkdir(parents=True, exist_ok=True)
            lock_file = identity_file.with_name(identity_file.name + ".lock")
            with _origin_client_identity_file_lock(lock_file):
                try:
                    stored = identity_file.read_text(encoding="ascii").strip()
                except FileNotFoundError:
                    stored = ""
                except UnicodeDecodeError:
                    stored = ""
                if _is_valid_origin_client_id(stored):
                    _origin_client_id = stored
                    return stored

                generated = _ORIGIN_CLIENT_ID_PREFIX + "".join(
                    secrets.choice(_ORIGIN_CLIENT_ID_ALPHABET)
                    for _ in range(_ORIGIN_CLIENT_ID_LENGTH)
                )
                temporary_file = identity_file.with_name(
                    f"{identity_file.name}.{os.getpid()}.{threading.get_ident()}.tmp"
                )
                try:
                    with temporary_file.open("w", encoding="ascii") as identity_handle:
                        identity_handle.write(generated)
                        identity_handle.flush()
                        os.fsync(identity_handle.fileno())
                    os.replace(temporary_file, identity_file)
                finally:
                    temporary_file.unlink(missing_ok=True)
        except OSError as exc:
            raise NuvioAPIError("Could not persist the Nuvio sync client identity under DATA_DIR") from exc

        _origin_client_id = generated
        return generated


async def _pull_profile_settings(client, url, access_token, profile_id, adapter=TVSettings):
    rows = await _rpc(client, url, access_token, 'sync_pull_profile_settings_blob',
        {'p_profile_id': profile_id, 'p_platform': adapter.platform})
    if not isinstance(rows, list) or len(rows) > 1:
        raise NuvioAPIError('Nuvio returned invalid profile settings')
    if not rows:
        return {'version': adapter.version, 'features': {}}
    if not isinstance(rows[0], dict):
        raise NuvioAPIError('Nuvio returned invalid profile settings')
    blob = rows[0].get('settings_json')
    if blob == {}:
        return {'version': adapter.version, 'features': {}}
    if not isinstance(blob, dict) or not isinstance(blob.get('features'), dict):
        raise NuvioAPIError('Nuvio returned invalid profile settings')
    return blob


async def update_next_up_dismissals(client, url, access_token, profile_id, *, hide=(), show=(), seeds=None,
        on_written=None):
    """Merge per-content Next Up visibility without replacing other settings.

    Each platform owns a different representation of the same visibility intent.
    The caller holds the connection lock and supplies a refreshed session.
    """
    hidden = {content_key(key) for key in hide if str(key).strip()}
    visible = {content_key(key) for key in show if str(key).strip()}
    if not hidden and not visible:
        return False
    # Generic callers may not have fetched history. Explicit projections pass
    # seeds (including {}) to avoid redundant pulls or resurrecting cleared data.
    if seeds is None and hidden - visible:
        records = await _pull_watched_items(client, url, access_token, profile_id)
        try:
            seeds = next_up_seeds(records)
        except ValueError as exc:
            raise NuvioAPIError(f'Nuvio mobile profile settings: {exc}') from exc
    changed = False
    for adapter in SETTINGS_ADAPTERS:
        try:
            original = await _pull_profile_settings(client, url, access_token, profile_id, adapter)
            blob, expected = adapter.merge(original, hidden, visible, seeds or {})
            if blob == original:
                if on_written and visible:
                    result = on_written({adapter.platform: {key: False for key in visible}})
                    if inspect.isawaitable(result):
                        await result
                continue
            previous = adapter.dismissals(original)
            delta = {key: key in expected for key in previous ^ expected}
            delta.update({key: False for key in visible})
            await _rpc(client, url, access_token, 'sync_push_profile_settings_blob',
                {'p_profile_id': profile_id, 'p_platform': adapter.platform, 'p_settings_json': blob})
            confirmed = await _pull_profile_settings(client, url, access_token, profile_id, adapter)
            if adapter.dismissals(confirmed) != expected:
                raise NuvioAPIError('Nuvio did not confirm Next Up visibility')
            if on_written and delta:
                result = on_written({adapter.platform: delta})
                if inspect.isawaitable(result):
                    await result
            changed = True
        except (NuvioAPIError, ValueError, TypeError, httpx.HTTPError) as exc:
            raise NuvioAPIError(f'Nuvio {adapter.platform} profile settings: {exc}') from exc
    return changed


# Nuvio (Supabase auth) rotates the refresh token on every use — each one is
# single-use, and the old one is permanently rejected the moment a new one is
# issued. Every function below that refreshes a session accepts this optional
# callback and invokes it immediately once the new token exists, so callers
# can persist it before attempting any further work that might fail. Without
# this, a failure partway through a pull/push (or two overlapping requests
# racing on the same stale token) silently strands the connection on a
# refresh token Nuvio will never accept again, with no way to recover short
# of a full re-authentication.
OnRefresh = Callable[["NuvioSession"], Awaitable[None]] | None

_connection_locks: dict[int, asyncio.Lock] = {}


def connection_lock(connection_id: int) -> asyncio.Lock:
    """Shared per-connection lock guarding Nuvio's single-use refresh token.

    Any two operations against the same connection that both read the
    current refresh token and then redeem it are racing: whichever reaches
    Nuvio second gets "refresh_token_already_used". Used across both
    routers/sync.py and routers/auth.py so status checks, pulls, and pushes
    for one connection never overlap.
    """
    return _connection_locks.setdefault(connection_id, asyncio.Lock())


def parse_profile_id(value: str | None) -> int:
    try:
        profile_id = int(value or "")
    except (TypeError, ValueError):
        raise NuvioAPIError("Nuvio profile must be an integer from 1 to 6")
    if profile_id < 1 or profile_id > 6:
        raise NuvioAPIError("Nuvio profile must be an integer from 1 to 6")
    return profile_id


@dataclass(frozen=True)
class NuvioSession:
    access_token: str
    refresh_token: str
    expires_in: int
    # Stable identity from the authenticated server response, not credentials.
    account_id: str | None = None


@dataclass
class _CachedSession:
    lock: asyncio.Lock = dataclass_field(default_factory=asyncio.Lock, repr=False)
    session: NuvioSession | None = dataclass_field(default=None, repr=False)
    expires_at: float = 0


_session_cache: OrderedDict[str, _CachedSession] = OrderedDict()
_SESSION_CACHE_SIZE = 512
_SESSION_EXPIRY_MARGIN = 30


def _session_key(url, refresh_token):
    credentials = '\0'.join((_base_url(url), _public_headers()['apikey'], refresh_token))
    return hashlib.sha256(credentials.encode()).hexdigest()


def _remember_session(key, cached):
    _session_cache[key] = cached
    _session_cache.move_to_end(key)
    # Keep active refreshes coordinated even when the cache is full.
    for oldest in list(_session_cache):
        if len(_session_cache) <= _SESSION_CACHE_SIZE:
            break
        if not _session_cache[oldest].lock.locked():
            del _session_cache[oldest]


def _reject_cached_session(access_token):
    rejected = [(key, cached) for key, cached in _session_cache.items()
        if cached.session and cached.session.access_token == access_token]
    for key, cached in rejected:
        cached.session = None
        del _session_cache[key]


def _base_url(url: str) -> str:
    return url.rstrip("/")


def _public_headers() -> dict[str, str]:
    return {
        "apikey": os.getenv("NUVIO_APP_ANON_KEY") or DEFAULT_APP_ANON_KEY,
        "Content-Type": "application/json",
    }


def _auth_headers(access_token: str) -> dict[str, str]:
    return {**_public_headers(), "Authorization": f"Bearer {access_token}"}


async def _raise_api_error(response: httpx.Response, operation: str) -> None:
    if response.is_success:
        return
    try:
        payload = response.json()
        # Nuvio's Supabase-based auth errors use "msg"/"error_code" (e.g.
        # {"error_code": "refresh_token_already_used", "msg": "Invalid Refresh
        # Token: Already Used"}); its RPC errors use "message"/"error". Check
        # both shapes so the real reason reaches logs and the UI instead of a
        # bare status code.
        detail = (
            payload.get("msg")
            or payload.get("message")
            or payload.get("error_description")
            or payload.get("error_code")
            or payload.get("error")
        )
    except (ValueError, AttributeError):
        detail = None
    suffix = f": {detail}" if detail else ""
    raise NuvioAPIError(f"Nuvio {operation} failed ({response.status_code}){suffix}")


def _parse_session(payload: dict[str, Any]) -> NuvioSession:
    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token")
    if not access_token or not refresh_token:
        raise NuvioAPIError("Nuvio authentication returned an incomplete session")
    return NuvioSession(
        access_token=str(access_token),
        refresh_token=str(refresh_token),
        expires_in=int(payload.get("expires_in") or 0),
        account_id=str(payload["user"]["id"]) if isinstance(payload.get("user"), dict)
        and payload["user"].get("id") else None,
    )


async def sign_in(url: str, email: str, password: str) -> NuvioSession:
    async with service_async_client(timeout=20.0, follow_redirects=False) as client:
        response = await client.post(
            f"{_base_url(url)}/auth/v1/token",
            params={"grant_type": "password"},
            headers=_public_headers(),
            json={"email": email, "password": password},
        )
    await _raise_api_error(response, "sign-in")
    return _parse_session(response.json())


async def refresh_session(
    url: str,
    refresh_token: str,
    client: httpx.AsyncClient | None = None,
) -> NuvioSession:
    """Reuse a credential's access token until expiry, coordinating refreshes."""
    key = _session_key(url, refresh_token)
    cached = _session_cache.get(key)
    if cached is None:
        cached = _CachedSession()
    _session_cache[key] = cached
    async with cached.lock:
        _remember_session(key, cached)
        remaining = int(cached.expires_at - monotonic())
        if cached.session and remaining > _SESSION_EXPIRY_MARGIN:
            session = cached.session
        else:
            # A previous caller may not have persisted a rotation yet. Retain
            # the newest refresh credential even after access-token expiry.
            token = cached.session.refresh_token if cached.session else refresh_token
            started_at = monotonic()
            session = await _refresh_session(url, token, client)
            cached.session = session
            cached.expires_at = started_at + session.expires_in
            _remember_session(_session_key(url, session.refresh_token), cached)
        remaining = max(0, int(cached.expires_at - monotonic()))
    # Prune after unlocking too, including old aliases of this session.
    _remember_session(_session_key(url, session.refresh_token), cached)
    return NuvioSession(session.access_token, session.refresh_token, remaining, session.account_id)


async def _refresh_session(url, refresh_token, client=None):
    owns_client = client is None
    if client is None:
        client = service_async_client(timeout=20.0, follow_redirects=False)
    try:
        response = await client.post(
            f"{_base_url(url)}/auth/v1/token",
            params={"grant_type": "refresh_token"},
            headers=_public_headers(),
            json={"refresh_token": refresh_token},
        )
        await _raise_api_error(response, "token refresh")
        return _parse_session(response.json())
    finally:
        if owns_client:
            await client.aclose()


async def _rpc(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    function_name: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    """POST to one Supabase RPC function, retrying a transient network/
    timeout failure a couple of times before giving up (#389).

    Only retries when no response came back at all - an actual response
    (checked by _raise_api_error below) is definitive and never retried,
    since these RPC calls include writes (sync_push_*) that must not be
    blindly resent once the server has actually answered. Safe to retry the
    request itself: unlike sign_in/refresh_session's single-use refresh
    token, this endpoint has no such one-shot state to lose on a resend.
    """
    rpc_payload = payload
    if function_name in _ORIGIN_CLIENT_ID_MUTATION_RPCS:
        rpc_payload = {
            **(payload or {}),
            # Always use this installation's identity, even if a caller
            # accidentally included a request-scoped value.
            "p_origin_client_id": _get_origin_client_id(),
        }
    for attempt in range(_RPC_MAX_RETRIES + 1):
        try:
            response = await client.post(
                f"{_base_url(url)}/rest/v1/rpc/{function_name}",
                headers=_auth_headers(access_token),
                json=rpc_payload,
            )
            break
        except _RPC_RETRYABLE_EXCEPTIONS as exc:
            if attempt == _RPC_MAX_RETRIES:
                raise
            print(f"  Nuvio RPC {function_name} failed ({exc.__class__.__name__}), retrying ({attempt + 1}/{_RPC_MAX_RETRIES})...")
            await asyncio.sleep(_RPC_RETRY_DELAYS[attempt])
    if response.status_code == 401:
        _reject_cached_session(access_token)
    await _raise_api_error(response, function_name)
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


async def get_profiles(
    url: str,
    access_token: str,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    owns_client = client is None
    if client is None:
        client = service_async_client(timeout=20.0, follow_redirects=False)
    try:
        profiles = await _rpc(client, url, access_token, "sync_pull_profiles")
        return profiles if isinstance(profiles, list) else []
    finally:
        if owns_client:
            await client.aclose()


async def authenticate(url: str, email: str, password: str) -> tuple[NuvioSession, list[dict[str, Any]]]:
    session = await sign_in(url, email, password)
    profiles = await get_profiles(url, session.access_token)
    return session, profiles


async def validate_connection(
    url: str,
    refresh_token: str,
    profile_id: int | None = None,
    *,
    on_refresh: OnRefresh = None,
) -> tuple[NuvioSession, list[dict[str, Any]]]:
    async with service_async_client(timeout=20.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        if on_refresh:
            await on_refresh(session)
        profiles = await get_profiles(url, session.access_token, client=client)
    if profile_id is not None and not any(int(profile.get("profile_index") or 0) == profile_id for profile in profiles):
        raise NuvioAPIError(f"Nuvio profile {profile_id} was not found")
    return session, profiles


def _canonical_content_type(row: dict[str, Any]) -> dict[str, Any]:
    """Nuvio clients use both TV labels; downstream tracking uses series."""
    if str(row.get('content_type') or '').strip().lower() == 'tv':
        return {**row, 'content_type': 'series'}
    return row


async def _pull_library(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    profile_id: int,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = await _rpc(
            client,
            url,
            access_token,
            "sync_pull_library",
            {"p_profile_id": profile_id, "p_limit": _PAGE_SIZE, "p_offset": offset},
        )
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise NuvioAPIError('Nuvio library pull returned an incomplete collection')
        items.extend(_canonical_content_type(row) for row in page)
        if len(page) < _PAGE_SIZE:
            return items
        offset += _PAGE_SIZE


async def _pull_watched_items(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    profile_id: int,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_number = 1
    while True:
        page = await _rpc(
            client,
            url,
            access_token,
            "sync_pull_watched_items",
            {"p_profile_id": profile_id, "p_page": page_number, "p_page_size": _PAGE_SIZE},
        )
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise NuvioAPIError('Nuvio history pull returned an incomplete collection')
        items.extend(_canonical_content_type(row) for row in page)
        if len(page) < _PAGE_SIZE:
            return items
        page_number += 1


def _watched_history_key(item: dict[str, Any]) -> tuple[str, int | None, int | None]:
    content_id = str(item.get("content_id") or "").strip()
    if not content_id:
        raise NuvioAPIError("Nuvio watched item is missing content_id")

    def number_or_none(value: Any) -> int | None:
        return int(value) if value is not None else None

    try:
        season = number_or_none(item.get("season"))
        episode = number_or_none(item.get("episode"))
    except (TypeError, ValueError) as error:
        raise NuvioAPIError("Nuvio watched item has an invalid episode key") from error
    return content_id, season, episode


def _has_numeric_watched_at(item: dict[str, Any]) -> bool:
    value = item.get("watched_at")
    return isinstance(value, int) and not isinstance(value, bool)


async def _confirm_watched_history(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    profile_id: int,
    *,
    expected_present: list[dict[str, Any]] | None = None,
    expected_absent: list[dict[str, Any]] | None = None,
) -> None:
    expected_present = expected_present or []
    expected_absent = expected_absent or []
    if not expected_present and not expected_absent:
        return
    if any(not _has_numeric_watched_at(item) for item in expected_present):
        raise NuvioAPIError("Nuvio watched item requires a numeric watched_at value")
    remote = await _pull_watched_items(client, url, access_token, profile_id)
    remote_by_key: dict[tuple[str, int | None, int | None], list[dict[str, Any]]] = {}
    for row in remote:
        remote_by_key.setdefault(_watched_history_key(row), []).append(row)
    missing = {_watched_history_key(row) for row in expected_present} - remote_by_key.keys()
    if missing:
        raise NuvioAPIError("Nuvio did not confirm the pushed watched items")
    invalid_date = any(
        not any(_has_numeric_watched_at(remote_row) for remote_row in remote_by_key[_watched_history_key(row)])
        for row in expected_present
    )
    if invalid_date:
        raise NuvioAPIError("Nuvio stored a watched item without a numeric watched_at value")
    still_present = {_watched_history_key(row) for row in expected_absent} & remote_by_key.keys()
    if still_present:
        raise NuvioAPIError("Nuvio did not confirm removal of watched items")


async def _pull_watch_progress(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    profile_id: int,
) -> list[dict[str, Any]]:
    # sync_pull_watch_progress does not accept a p_offset parameter — passing
    # one makes PostgREST 404 with "could not find the function" because no
    # matching signature exists. The RPC always returns the full in-progress
    # list (bounded, unlike watch history) in a single call.
    rows = await _rpc(
        client,
        url,
        access_token,
        "sync_pull_watch_progress",
        {"p_profile_id": profile_id, "p_limit": 200},
    )
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise NuvioAPIError('Nuvio progress pull returned an incomplete collection')
    return [_canonical_content_type(row) for row in rows]


_PULL_CATEGORIES = frozenset(("library", "watched_items", "watch_progress"))


def pull_categories(conn):
    return frozenset(category for category, enabled in (
        ("library", conn.sync_collection),
        ("watched_items", conn.sync_watched),
        ("watch_progress", conn.sync_playback),
    ) if enabled)


@dataclass(frozen=True)
class PullProbe:
    session: NuvioSession = dataclass_field(repr=False)
    marker: dict = dataclass_field(repr=False)
    started_at: datetime
    expires_at: float

    def usable(self, refresh_token):
        return self.session.refresh_token == refresh_token and monotonic() < self.expires_at


async def prepare_pull(url, refresh_token, profile_id, *, on_refresh=None, categories=_PULL_CATEGORIES):
    """Read change markers and retain the authenticated context for a follow-up pull."""
    started_at = datetime.now(timezone.utc).replace(tzinfo=None)
    async with service_async_client(timeout=30, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        expires_at = monotonic() + session.expires_in - 5
        if on_refresh:
            await on_refresh(session)
        profiles = await get_profiles(url, session.access_token, client=client)
        if not any(int(profile.get("profile_index") or 0) == profile_id for profile in profiles):
            raise NuvioAPIError("Nuvio profile was not found")
        marker = {}
        for category in sorted(categories):
            cursor = await _rpc(client, url, session.access_token,
                                f"sync_get_{category}_delta_cursor", {"p_profile_id": profile_id})
            if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
                raise NuvioAPIError("Nuvio returned an invalid change cursor")
            marker[category] = cursor
        if "watch_progress" in categories:
            for adapter in SETTINGS_ADAPTERS:
                marker[adapter.platform] = await _pull_profile_settings(
                    client, url, session.access_token, profile_id, adapter)
    return PullProbe(session, marker, started_at, expires_at)


async def pull_change_marker(url, refresh_token, profile_id, *, on_refresh=None):
    probe = await prepare_pull(url, refresh_token, profile_id, on_refresh=on_refresh)
    return probe.marker


async def pull_sync_data(
    url: str,
    refresh_token: str,
    profile_id: int,
    *,
    on_refresh: OnRefresh = None,
    categories=_PULL_CATEGORIES,
    probe: PullProbe | None = None,
) -> tuple[NuvioSession, dict[str, Any]]:
    async with service_async_client(timeout=30.0, follow_redirects=False) as client:
        if probe and probe.usable(refresh_token):
            session = probe.session
        else:
            probe = None
            session = await refresh_session(url, refresh_token, client=client)
            if on_refresh:
                await on_refresh(session)
            profiles = await get_profiles(url, session.access_token, client=client)
            if not any(int(profile.get("profile_index") or 0) == profile_id for profile in profiles):
                raise NuvioAPIError(f"Nuvio profile {profile_id} was not found")
        endpoints = {
            "library": ("library", _pull_library),
            "watched_items": ("watched", _pull_watched_items),
            "watch_progress": ("progress", _pull_watch_progress),
        }
        requested = [endpoints[category] for category in sorted(categories)]
        results = await asyncio.gather(*(pull(client, url, session.access_token, profile_id) for _, pull in requested))
        data = {"library": [], "watched": [], "progress": [], "cw_visibility": {}}
        data.update({key: rows for (key, _), rows in zip(requested, results)})
        if "watch_progress" in categories:
            for adapter in SETTINGS_ADAPTERS:
                try:
                    blob = probe.marker[adapter.platform] if probe else await _pull_profile_settings(
                        client, url, session.access_token, profile_id, adapter)
                    data["cw_visibility"][adapter.platform] = sorted(adapter.dismissals(blob))
                except (NuvioAPIError, ValueError, TypeError, httpx.HTTPError) as exc:
                    # A failed visibility read leaves that platform's baseline intact.
                    logger.warning("Nuvio %s visibility pull unavailable (%s)", adapter.platform, type(exc).__name__)
    return session, data


_LIBRARY_PUSH_FIELDS = (
    "content_id",
    "content_type",
    "name",
    "poster",
    "poster_shape",
    "background",
    "description",
    "release_info",
    "imdb_rating",
    "genres",
    "addon_base_url",
    "added_at",
)


def _library_push_item(item: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for field in _LIBRARY_PUSH_FIELDS:
        if field not in item:
            continue
        value = item[field]
        if value is None or value == "" or (field == "genres" and not value):
            continue
        cleaned[field] = value
    return cleaned


async def push_library(
    url: str,
    refresh_token: str,
    profile_id: int,
    items: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
) -> NuvioSession:
    """Replace a Nuvio library while preserving remote playback metadata."""
    async with service_async_client(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        if on_refresh:
            await on_refresh(session)
        remote_items = await _pull_library(
            client,
            url,
            session.access_token,
            profile_id,
        )
        remote_by_id = {
            str(item.get("content_id")): _library_push_item(item)
            for item in remote_items
            if item.get("content_id")
        }
        snapshot: list[dict[str, Any]] = []
        for item in items:
            content_id = str(item.get("content_id") or "")
            if not content_id:
                continue
            snapshot.append({
                **remote_by_id.get(content_id, {}),
                **_library_push_item(item),
            })
        await _rpc(
            client,
            url,
            session.access_token,
            "sync_push_library",
            {"p_profile_id": profile_id, "p_items": snapshot},
        )
    return session


async def merge_library(
    url: str,
    refresh_token: str,
    profile_id: int,
    *,
    additions: list[dict[str, Any]],
    removed_content_ids: set[str],
    on_refresh: OnRefresh = None,
) -> tuple[NuvioSession, int]:
    """Read, merge, and safely replace a Nuvio library snapshot."""
    async with service_async_client(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        if on_refresh:
            await on_refresh(session)
        remote_items = await _pull_library(
            client,
            url,
            session.access_token,
            profile_id,
        )
        merged = {
            str(item.get("content_id")): _library_push_item(item)
            for item in remote_items
            if item.get("content_id")
        }
        for content_id in removed_content_ids:
            merged.pop(content_id, None)
        for item in additions:
            content_id = str(item.get("content_id") or "")
            if not content_id:
                continue
            existing = merged.get(content_id, {})
            merged[content_id] = {
                **existing,
                **_library_push_item(item),
            }
        await _rpc(
            client,
            url,
            session.access_token,
            "sync_push_library",
            {
                "p_profile_id": profile_id,
                "p_items": list(merged.values()),
            },
        )
    return session, len(merged)




async def _push_sync_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    watched_items: list[dict[str, Any]] | None = None,
    progress_items: list[dict[str, Any]] | None = None,
    *,
    on_refresh: OnRefresh = None,
    verify_watched_items: bool = False,
) -> NuvioSession:
    if verify_watched_items and any(not _has_numeric_watched_at(item) for item in watched_items or []):
        raise NuvioAPIError("Nuvio watched item requires a numeric watched_at value")
    async with service_async_client(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        if on_refresh:
            await on_refresh(session)
        for function_name, items_key, items in (
            ("sync_push_watched_items", "p_items", watched_items or []),
            ("sync_push_watch_progress", "p_entries", progress_items or []),
        ):
            for offset in range(0, len(items), _PAGE_SIZE):
                await _rpc(
                    client,
                    url,
                    session.access_token,
                    function_name,
                    {"p_profile_id": profile_id, items_key: items[offset : offset + _PAGE_SIZE]},
                )
        if verify_watched_items:
            await _confirm_watched_history(
                client,
                url,
                session.access_token,
                profile_id,
                expected_present=watched_items,
            )
    return session


async def push_watched_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    items: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
    verify: bool = False,
) -> NuvioSession:
    return await _push_sync_items(
        url, refresh_token, profile_id, watched_items=items,
        on_refresh=on_refresh, verify_watched_items=verify,
    )




async def push_sync_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    watched_items: list[dict[str, Any]],
    progress_items: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
) -> NuvioSession:
    return await _push_sync_items(
        url,
        refresh_token,
        profile_id,
        watched_items=watched_items,
        progress_items=progress_items,
        on_refresh=on_refresh,
    )


async def delete_watched_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    keys: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
    verify: bool = False,
) -> NuvioSession:
    async with service_async_client(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        if on_refresh:
            await on_refresh(session)
        for offset in range(0, len(keys), _PAGE_SIZE):
            await _rpc(
                client,
                url,
                session.access_token,
                "sync_delete_watched_items",
                {"p_profile_id": profile_id, "p_keys": keys[offset : offset + _PAGE_SIZE]},
            )
        if verify:
            await _confirm_watched_history(
                client,
                url,
                session.access_token,
                profile_id,
                expected_absent=keys,
            )
    return session


async def sync_watched_delta(url, refresh_token, profile_id, additions, removals, *, on_refresh=None, on_snapshot=None):
    """Write only missing watch states and share the verified snapshot with Next Up."""
    async with service_async_client(timeout=30, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        if on_refresh:
            await on_refresh(session)
        remote = await _pull_watched_items(client, url, session.access_token, profile_id)
        present = {_watched_history_key(row) for row in remote}
        additions = [row for row in additions if _watched_history_key(row) not in present and _has_numeric_watched_at(row)]
        removals = [row for row in removals if _watched_history_key(row) in present]
        for method, field, rows in (
            ('sync_push_watched_items', 'p_items', additions),
            ('sync_delete_watched_items', 'p_keys', removals),
        ):
            for offset in range(0, len(rows), _PAGE_SIZE):
                await _rpc(client, url, session.access_token, method,
                    {'p_profile_id': profile_id, field: rows[offset:offset + _PAGE_SIZE]})
        if additions or removals:
            remote = await _pull_watched_items(client, url, session.access_token, profile_id)
        if on_snapshot:
            await on_snapshot(client, session.access_token, remote)
        return remote


async def clear_sync_data(
    url: str,
    refresh_token: str,
    profile_id: int,
    *,
    collection: bool = False,
    watched: bool = False,
    playback: bool = False,
    on_refresh: OnRefresh = None,
) -> dict[str, int]:
    """Clear only the selected Nuvio data buckets and confirm each mutation.

    Nuvio's library RPC is a full replacement, watched history has key-based
    delete RPCs, and playback has separate progress-key deletes. The Next Up
    preference is updated after playback is removed because the app can derive
    that surface from retained watched history.
    """
    if not (collection or watched or playback):
        raise NuvioAPIError("Select at least one Nuvio data category to clear")

    async with service_async_client(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client)
        if on_refresh:
            await on_refresh(session)

        # Read every selected bucket before the first write. In particular,
        # playback has a bounded pull, so refuse to start a multi-bucket clear
        # when the endpoint may have truncated the key set.
        library_rows = (
            await _pull_library(client, url, session.access_token, profile_id)
            if collection else []
        )
        watched_rows = (
            await _pull_watched_items(client, url, session.access_token, profile_id)
            if watched or playback else []
        )
        progress_rows = (
            await _pull_watch_progress(client, url, session.access_token, profile_id)
            if playback else []
        )
        if playback and len(progress_rows) >= 200:
            raise NuvioAPIError(
                "Nuvio returned the maximum watch-progress page; refusing an incomplete clear"
            )

        watched_keys: list[dict[str, Any]] = []
        for row in watched_rows if watched else []:
            content_id, season, episode = _watched_history_key(row)
            key: dict[str, Any] = {"content_id": content_id}
            if season is not None:
                key["season"] = season
            if episode is not None:
                key["episode"] = episode
            watched_keys.append(key)
        watched_keys = list({
            (key["content_id"], key.get("season"), key.get("episode")): key
            for key in watched_keys
        }.values())

        progress_keys: list[str] = []
        for row in progress_rows:
            key = str(row.get("progress_key") or "").strip()
            if not key:
                raise NuvioAPIError(
                    "Nuvio progress row has no progress_key; refusing an unsafe clear"
                )
            progress_keys.append(key)
        progress_keys = list(dict.fromkeys(progress_keys))

        if collection:
            await _rpc(
                client,
                url,
                session.access_token,
                "sync_push_library",
                {"p_profile_id": profile_id, "p_items": []},
            )
            if await _pull_library(client, url, session.access_token, profile_id):
                raise NuvioAPIError("Nuvio did not confirm library removal")

        if watched:
            for offset in range(0, len(watched_keys), _PAGE_SIZE):
                await _rpc(
                    client,
                    url,
                    session.access_token,
                    "sync_delete_watched_items",
                    {
                        "p_profile_id": profile_id,
                        "p_keys": watched_keys[offset : offset + _PAGE_SIZE],
                    },
                )
            if await _pull_watched_items(client, url, session.access_token, profile_id):
                raise NuvioAPIError("Nuvio did not confirm watched-history removal")
            await _confirm_watched_history(
                client,
                url,
                session.access_token,
                profile_id,
                expected_absent=watched_keys,
            )

        if playback:
            for offset in range(0, len(progress_keys), _PAGE_SIZE):
                await _rpc(
                    client,
                    url,
                    session.access_token,
                    "sync_delete_watch_progress",
                    {
                        "p_profile_id": profile_id,
                        "p_keys": progress_keys[offset : offset + _PAGE_SIZE],
                    },
                )
            remaining = await _pull_watch_progress(
                client, url, session.access_token, profile_id,
            )
            if remaining:
                raise NuvioAPIError("Nuvio did not confirm playback progress removal")

        if playback:
            retained_history = [] if watched else watched_rows
            retained_progress = []  # Playback was selected and has been removed.
            hidden_content_ids = {
                str(row.get("content_id") or "").strip()
                for row in [*retained_history, *retained_progress]
                if str(row.get("content_type") or "").strip().lower() in {"series", "tv"}
                and str(row.get("content_id") or "").strip()
            }
            await update_next_up_dismissals(
                client,
                url,
                session.access_token,
                profile_id,
                hide=hidden_content_ids,
                seeds=next_up_seeds(retained_history),
            )

        return {
            "collection": len(library_rows) if collection else 0,
            "watched": len(watched_keys) if watched else 0,
            "playback": len(progress_keys) if playback else 0,
        }
