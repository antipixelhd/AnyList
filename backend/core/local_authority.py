"""Deployment-level local-authority policy per metadata provider (3.1.4a).

Unset/false preserves the remote-capable path for self-hosted installations and
development slots without mirrors. When enabled for a provider, the local
database is authoritative across search, browse, direct links, detail
construction, enrichment, and background job admission. Backloggd imports may
resolve missing games remotely in the importing task only.
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

from core.config import settings

_backloggd_task = ContextVar('backloggd_task', default=None)


@contextmanager
def backloggd_igdb_lookup():
    # Provider admission can spawn background tasks which inherit context.
    token = _backloggd_task.set(asyncio.current_task())
    try:
        yield
    finally:
        _backloggd_task.reset(token)


def is_local(provider: str | None) -> bool:
    """Return True when the given provider operates strictly from local data."""
    if not provider:
        return False
    name = provider.lower()
    if name == 'igdb':
        if _backloggd_task.get() is not None and _backloggd_task.get() is asyncio.current_task():
            return False
        return bool(getattr(settings, 'local_igdb_available', False))
    return False


def forbid_remote(provider: str | None) -> None:
    """Hard transport/admission guard preventing outbound calls for local providers."""
    if is_local(provider):
        from core.catalogue_providers import ProviderError
        raise ProviderError('local_authority_only')
