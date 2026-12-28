import datetime
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx

from core import radarr, trakt, tvdb, watch_dates, watch_echo
from core.tracking_rules import normalize_score
from core.url_validator import _is_blocked_ip


class SlopAuditBugfixTests(unittest.IsolatedAsyncioTestCase):
    def test_url_validator_blocks_unspecified_and_multicast_ranges(self) -> None:
        self.assertTrue(_is_blocked_ip("0.0.0.1"))
        self.assertTrue(_is_blocked_ip("::"))
        self.assertTrue(_is_blocked_ip("224.0.0.1"))
        self.assertTrue(_is_blocked_ip("ff02::1"))
        self.assertFalse(_is_blocked_ip("127.0.0.1"))
        self.assertFalse(_is_blocked_ip("::1"))
        self.assertFalse(_is_blocked_ip("192.168.1.50"))

    def test_normalize_score_rejects_non_positive_or_non_finite_increment(self) -> None:
        for bad in (0, -0.5, float("nan"), float("inf")):
            with self.subTest(increment=bad), self.assertRaises(ValueError):
                normalize_score(5.0, increment=bad)

    def test_watch_echo_prunes_expired_and_caps_queue(self) -> None:
        watch_echo._recently_pushed_watched.clear()
        old = datetime.datetime.utcnow() - watch_echo._PUSHED_WATCHED_TTL - datetime.timedelta(seconds=5)
        watch_echo._recently_pushed_watched[(1, 10)] = [old, old]
        watch_echo.mark_pushed_watched(1, 10)
        self.assertEqual(len(watch_echo._recently_pushed_watched[(1, 10)]), 1)
        for _ in range(watch_echo._MAX_PENDING_PER_KEY + 20):
            watch_echo.mark_pushed_watched(1, 10)
        self.assertEqual(len(watch_echo._recently_pushed_watched[(1, 10)]), watch_echo._MAX_PENDING_PER_KEY)

    def test_inferred_watch_datetime_never_returns_none(self) -> None:
        result = watch_dates.inferred_watch_datetime("not-a-real-date")
        self.assertIsInstance(result, datetime.datetime)

    async def test_trakt_poll_device_token_raises_on_permanent_400_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "expired_token"}, request=request)

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient
        with patch.object(trakt.httpx, "AsyncClient", side_effect=lambda **kw: real_client(transport=transport, **kw)):
            with self.assertRaises(httpx.HTTPStatusError):
                await trakt.poll_device_token("cid", "csec", "code")

    async def test_trakt_poll_device_token_returns_none_on_empty_400_pending(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, content=b"", request=request)

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient
        with patch.object(trakt.httpx, "AsyncClient", side_effect=lambda **kw: real_client(transport=transport, **kw)):
            self.assertIsNone(await trakt.poll_device_token("cid", "csec", "code"))

    async def test_tvdb_search_series_uses_literal_removeprefix(self) -> None:
        payload = {"data": [{"tvdb_id": "series-12345", "name": "Test Show"}, {"tvdb_id": "s123", "name": "Malformed"}]}
        with patch.object(tvdb, "_get", AsyncMock(return_value=payload)):
            results = await tvdb.search_series("Test", api_key="key")
        self.assertEqual([r["tvdb_id"] for r in results], [12345])

    async def test_radarr_add_movie_preserves_original_exception_type(self) -> None:
        class CustomClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, *args, **kwargs):
                raise RuntimeError("boom")

        with patch.object(radarr, "service_async_client", return_value=CustomClient()):
            with self.assertRaises(RuntimeError):
                await radarr.add_movie("http://radarr.local", "tok", 550, "Fight Club", "/movies", 1)


if __name__ == "__main__":
    unittest.main()
