import ipaddress

from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.middleware import SlowAPIMiddleware


# Single shared limiter instance imported by main.py (app setup)
# and by routers that need per-endpoint rate limits.
class ApiLimiter(Limiter):
    """Expose our middleware policy from public constructor/configuration inputs."""

    def __init__(
        self,
        key_func=get_remote_address,
        *,
        default_limits=(),
        application_limits=(),
        **kwargs,
    ):
        super().__init__(
            key_func=key_func,
            default_limits=list(default_limits),
            application_limits=list(application_limits),
            **kwargs,
        )
        self.has_global_limits = bool(
            default_limits
            or application_limits
            or self.get_app_config("RATELIMIT_DEFAULT", None)
            or self.get_app_config("RATELIMIT_APPLICATION", None)
        )


def _valid_ip(value: str | None) -> str | None:
    """Return a normalized IP from a forwarded value, if it is one address."""
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value.strip().strip('"[]')))
    except ValueError:
        return None


def client_ip_key(request: Request) -> str:
    """Choose a rate-limit key without trusting headers from public peers.

    Astro and the backend share a loopback hop. Forwarded headers are only
    authoritative when that hop is the direct peer, otherwise the socket peer
    remains the key and client-supplied headers cannot evade throttles.
    """
    peer = _valid_ip(getattr(request.client, "host", None)) if request.client else None
    unix_peer = request.client is None and request.scope.get("server") is None
    if unix_peer or (peer is not None and ipaddress.ip_address(peer).is_loopback):
        for header in ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP"):
            value = request.headers.get(header)
            if header == "X-Forwarded-For" and value:
                for candidate in value.split(","):
                    forwarded = _valid_ip(candidate)
                    if forwarded:
                        return forwarded
            else:
                forwarded = _valid_ip(value)
                if forwarded:
                    return forwarded
    return get_remote_address(request)


limiter = ApiLimiter(key_func=client_ip_key)


class GlobalRateLimitMiddleware:
    """Endpoint decorators enforce route limits without a second route scan.

    Global limits, including environment/file configuration, retain SlowAPI's
    middleware. Headers, keys and storage remain owned by the library.
    """

    def __init__(self, app):
        self.app = app
        self.global_limits = SlowAPIMiddleware(app)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            current = scope["app"].state.limiter
            if current.enabled and current.has_global_limits:
                return await self.global_limits(scope, receive, send)
        return await self.app(scope, receive, send)
