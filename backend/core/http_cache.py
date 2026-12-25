"""RFC 9110 weak ETag + 304 Not Modified ASGI middleware for read-only JSON APIs.

Computes a fast blake2s weak ETag over already-serialized JSON bytes for safe
``GET``/``HEAD`` read endpoints and responds with a 0-byte ``304 Not Modified``
when ``If-None-Match`` matches.

Privacy and cache safety:
- Never modifies ``Cache-Control`` (so ``private, no-store`` guarantees remain
  intact for every authenticated route and existing backend contract).
- Never intercepts streaming responses (``stream=true`` / NDJSON / SSE),
  non-JSON payloads, non-200 status codes, ``Set-Cookie`` responses, or
  sensitive auth/admin/sync/connection routes.
- Runs after auth/authorization inside the route handler, so ``401``/``403``
  responses are never turned into ``304``.
"""
from __future__ import annotations

import hashlib
from typing import Iterable

_ELIGIBLE_PREFIXES = (
    "/tracking/",
    "/catalogue/",
    "/lists/",
    "/shows/",
    "/media/poster-wall",
    "/media/discover",
    "/media/search",
    "/media/trending",
    "/media/popular",
    "/media/upcoming",
    "/media/top-rated",
    "/media/airing-today",
)
_EXCLUDED_SUBSTRINGS = (
    "stream=true",
    "stream=1",
)
_MAX_ETAG_BYTES = 8 * 1024 * 1024  # 8 MiB safety ceiling


def _is_eligible_request(scope: dict) -> bool:
    if scope.get("type") != "http":
        return False
    method = scope.get("method")
    if method not in ("GET", "HEAD"):
        return False
    path = scope.get("path") or ""
    if not path.startswith(_ELIGIBLE_PREFIXES):
        return False
    qs = scope.get("query_string") or b""
    if qs:
        qs_lower = qs.decode("latin-1").lower()
        for token in _EXCLUDED_SUBSTRINGS:
            if token in qs_lower:
                return False
    return True


def weak_etag_for_bytes(body: bytes) -> str:
    digest = hashlib.blake2s(body, digest_size=12).hexdigest()
    return f'W/"{digest}"'


def _strip_weak_prefix(tag: str) -> str:
    value = tag.strip()
    if value.startswith(("W/", "w/")):
        return value[2:].strip()
    return value


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 §13.1.2 weak ETag comparison against an If-None-Match header."""
    if not if_none_match or not etag:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    target = _strip_weak_prefix(etag)
    for part in raw.split(","):
        if _strip_weak_prefix(part) == target:
            return True
    return False


def _header_value(headers: Iterable[tuple[bytes, bytes]], name_lower: bytes) -> bytes | None:
    for key, value in headers:
        if key.lower() == name_lower:
            return value
    return None


def _not_modified_headers(
    original_headers: list[tuple[bytes, bytes]],
    etag_bytes: bytes,
) -> list[tuple[bytes, bytes]]:
    kept = []
    for key, value in original_headers:
        lower = key.lower()
        if lower in (
            b"cache-control",
            b"vary",
            b"expires",
            b"date",
            b"content-location",
            b"x-anylist-slot",
            b"x-anylist-version",
            b"access-control-allow-origin",
            b"access-control-allow-credentials",
            b"access-control-expose-headers",
        ):
            kept.append((key, value))
    kept.append((b"etag", etag_bytes))
    return kept


class ConditionalETagMiddleware:
    """Pure ASGI middleware adding weak ``ETag`` + ``304 Not Modified`` to JSON reads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not _is_eligible_request(scope):
            await self.app(scope, receive, send)
            return

        if_none_match_raw = _header_value(scope.get("headers") or (), b"if-none-match")
        if_none_match = if_none_match_raw.decode("latin-1") if if_none_match_raw else None

        start_message: dict | None = None
        passthrough = False
        chunks: list[bytes] = []
        buffered_bytes = 0

        async def send_wrapper(message: dict):
            nonlocal start_message, passthrough, buffered_bytes

            msg_type = message["type"]
            if msg_type == "http.response.start":
                status = message.get("status", 200)
                raw_headers = list(message.get("headers") or ())
                ct = (_header_value(raw_headers, b"content-type") or b"").lower()
                has_etag = _header_value(raw_headers, b"etag") is not None
                has_set_cookie = _header_value(raw_headers, b"set-cookie") is not None
                is_json = ct.startswith(b"application/json")
                if status != 200 or not is_json or has_etag or has_set_cookie:
                    passthrough = True
                    await send(message)
                    return
                start_message = {**message, "headers": raw_headers}
                return

            if msg_type != "http.response.body" or passthrough or start_message is None:
                await send(message)
                return

            chunk = message.get("body") or b""
            more_body = bool(message.get("more_body", False))

            if buffered_bytes + len(chunk) > _MAX_ETAG_BYTES:
                # Exceeded safety cap — flush buffered data untouched without ETag.
                passthrough = True
                await send(start_message)
                start_message = None
                for prev in chunks:
                    if prev:
                        await send({"type": "http.response.body", "body": prev, "more_body": True})
                chunks.clear()
                await send(message)
                return

            if chunk:
                chunks.append(chunk)
                buffered_bytes += len(chunk)

            if more_body:
                return

            body = chunks[0] if len(chunks) == 1 else b"".join(chunks)
            chunks.clear()
            etag = weak_etag_for_bytes(body)
            etag_bytes = etag.encode("ascii")
            orig_headers: list[tuple[bytes, bytes]] = start_message["headers"]
            start_message = None

            if if_none_match and etag_matches(if_none_match, etag):
                await send({
                    "type": "http.response.start",
                    "status": 304,
                    "headers": _not_modified_headers(orig_headers, etag_bytes),
                })
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return

            out_headers = list(orig_headers)
            out_headers.append((b"etag", etag_bytes))
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": out_headers,
            })
            await send({"type": "http.response.body", "body": body, "more_body": False})

        await self.app(scope, receive, send_wrapper)
