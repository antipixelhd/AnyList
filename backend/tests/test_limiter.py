import unittest

import httpx
from fastapi import FastAPI, Request
from slowapi.errors import RateLimitExceeded
from slowapi.extension import _rate_limit_exceeded_handler
from slowapi.middleware import SlowAPIMiddleware

from core.limiter import ApiLimiter, client_ip_key


def request(peer, headers=()):
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers],
        "client": (peer, 1234),
        "server": ("backend", 80),
        "scheme": "http",
    })


class ClientIpLimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_forwarded_addresses_from_loopback_are_separate_buckets(self):
        self.assertEqual(
            client_ip_key(request("127.0.0.1", (("CF-Connecting-IP", "198.51.100.10"),))),
            "198.51.100.10",
        )
        self.assertEqual(
            client_ip_key(request("127.0.0.1", (("X-Forwarded-For", "198.51.100.11, 127.0.0.1"),))),
            "198.51.100.11",
        )

    async def test_forwarded_headers_from_public_peer_are_ignored(self):
        req = request("203.0.113.8", (("CF-Connecting-IP", "198.51.100.10"), ("X-Forwarded-For", "198.51.100.11")))
        self.assertEqual(client_ip_key(req), "203.0.113.8")

    async def test_eleventh_request_for_one_client_is_rejected(self):
        app = FastAPI()
        limiter = ApiLimiter(key_func=client_ip_key)
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
        app.add_middleware(SlowAPIMiddleware)

        @app.get("/")
        @limiter.limit("10/minute")
        async def limited(request: Request):
            return {"ok": True}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url="http://backend",
        ) as client:
            responses = [
                await client.get("/", headers={"CF-Connecting-IP": "198.51.100.20"})
                for _ in range(10)
            ]
            self.assertTrue(all(response.status_code == 200 for response in responses))
            self.assertEqual(
                (await client.get("/", headers={"CF-Connecting-IP": "198.51.100.20"})).status_code,
                429,
            )
            self.assertEqual(
                (await client.get("/", headers={"CF-Connecting-IP": "198.51.100.21"})).status_code,
                200,
            )
