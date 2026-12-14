"""Deployment-level local-authority policy per metadata provider (3.1.4a).

Unset/false preserves the remote-capable path for self-hosted installations and
development slots without mirrors. When enabled for a provider, the local
database is authoritative across search, browse, direct links, detail
construction, enrichment, and background job admission.
"""
from core.config import settings


def is_local(provider: str | None) -> bool:
    """Return True when the given provider operates strictly from local data."""
    if not provider:
        return False
    name = provider.lower()
    if name == 'igdb':
        return bool(getattr(settings, 'local_igdb_available', False))
    return False


def forbid_remote(provider: str | None) -> None:
    """Hard transport/admission guard preventing outbound calls for local providers."""
    if is_local(provider):
        from core.catalogue_providers import ProviderError
        raise ProviderError('local_authority_only')
