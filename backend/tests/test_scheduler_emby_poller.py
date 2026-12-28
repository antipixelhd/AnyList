import asyncio
import time
import unittest
from types import SimpleNamespace

from core.scheduler import _fetch_emby_sessions


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class _Client:
    def __init__(self, delay=0.01, failures=None):
        self.delay = delay
        self.failures = set(failures or ())
        self.calls = []
        self.active = 0
        self.max_active = 0

    async def get(self, url, headers):
        connection_id = url.split("//", 1)[1].split(".", 1)[0]
        self.calls.append((url, headers))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            if connection_id in self.failures:
                raise TimeoutError(connection_id)
            return _Response([{"Id": connection_id}])
        finally:
            self.active -= 1


class EmbyProgressPollerTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_fetch_is_bounded_and_isolates_dropped_connections(self):
        client = _Client(failures={"dead"})
        semaphore = asyncio.Semaphore(2)
        connections = [
            SimpleNamespace(url="https://one.example", token="one"),
            SimpleNamespace(url="https://dead.example", token="dead"),
            SimpleNamespace(url="https://three.example", token="three"),
        ]

        results = await asyncio.gather(
            *(_fetch_emby_sessions(client, conn, semaphore) for conn in connections),
            return_exceptions=True,
        )

        self.assertEqual(results[0], [{"Id": "one"}])
        self.assertIsInstance(results[1], TimeoutError)
        self.assertEqual(results[2], [{"Id": "three"}])
        self.assertLessEqual(client.max_active, 2)
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(client.calls[0][1], {"X-Emby-Token": "one"})

    async def test_one_client_can_be_reused_across_poll_cycles(self):
        client = _Client(delay=0)
        semaphore = asyncio.Semaphore(20)
        conn = SimpleNamespace(url="https://emby.example/", token="secret")

        await _fetch_emby_sessions(client, conn, semaphore)
        await _fetch_emby_sessions(client, conn, semaphore)

        self.assertEqual(len(client.calls), 2)

    async def test_parallel_latency_scales_with_batches_not_connections(self):
        client = _Client(delay=0.02)
        semaphore = asyncio.Semaphore(20)
        connections = [SimpleNamespace(url=f"https://{i}.example", token=str(i)) for i in range(10)]

        started = time.perf_counter()
        await asyncio.gather(*(_fetch_emby_sessions(client, c, semaphore) for c in connections))
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 0.1)

    async def test_fetch_cancellation_is_not_converted_to_server_failure(self):
        class CancelledClient:
            async def get(self, url, headers):
                raise asyncio.CancelledError()

        conn = SimpleNamespace(url="https://emby.example", token="secret")
        with self.assertRaises(asyncio.CancelledError):
            await _fetch_emby_sessions(CancelledClient(), conn, asyncio.Semaphore(1))

