import asyncio
import unittest
from unittest.mock import patch

from core import local_search_ram
from core.tmdb import _TTLCache


class LocalSearchSingleFlightTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_misses_coalesce_to_single_build(self):
        cache = _TTLCache(maxsize=64, compressed_json=True)
        calls = 0
        gate = asyncio.Event()

        async def builder():
            nonlocal calls
            calls += 1
            await gate.wait()
            return [{"id": 1, "name": "Dune"}]

        with patch.object(local_search_ram, "_search_cache", cache):
            tasks = [
                asyncio.create_task(local_search_ram.get_or_build(("scope", "quick_titles", "dune"), builder))
                for _ in range(25)
            ]
            await asyncio.sleep(0.01)
            gate.set()
            results = await asyncio.gather(*tasks)

        self.assertEqual(calls, 1)
        for result in results:
            self.assertEqual(result, [{"id": 1, "name": "Dune"}])
        self.assertEqual(cache.get(("scope", "quick_titles", "dune")), [{"id": 1, "name": "Dune"}])

    async def test_builder_failure_cleans_up_inflight_for_retry(self):
        cache = _TTLCache(maxsize=64, compressed_json=True)
        attempts = 0

        async def flaky_builder():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient db error")
            return [{"id": 2, "name": "Arrival"}]

        with patch.object(local_search_ram, "_search_cache", cache):
            with self.assertRaises(RuntimeError):
                await local_search_ram.get_or_build(("scope", "quick_titles", "arrival"), flaky_builder)
            recovered = await local_search_ram.get_or_build(("scope", "quick_titles", "arrival"), flaky_builder)

        self.assertEqual(attempts, 2)
        self.assertEqual(recovered, [{"id": 2, "name": "Arrival"}])

    async def test_waiter_cancellation_does_not_cancel_leader_build(self):
        cache = _TTLCache(maxsize=64, compressed_json=True)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_builder():
            started.set()
            await release.wait()
            return [{"id": 3, "name": "Blade Runner"}]

        with patch.object(local_search_ram, "_search_cache", cache):
            leader = asyncio.create_task(local_search_ram.get_or_build(("scope", "quick_titles", "blade"), slow_builder))
            await started.wait()
            waiter = asyncio.create_task(local_search_ram.get_or_build(("scope", "quick_titles", "blade"), slow_builder))
            await asyncio.sleep(0.01)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            release.set()
            result = await leader

        self.assertEqual(result, [{"id": 3, "name": "Blade Runner"}])


if __name__ == "__main__":
    unittest.main()
