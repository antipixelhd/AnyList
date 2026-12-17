"""Tests for unified worker wakeups, scheduler cadence, and IMDb script guards."""

import asyncio
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "worker-signals-test-only")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import contributor_ranks, game_mapping_scheduler, worker_signals


class WorkerSignalsTests(unittest.IsolatedAsyncioTestCase):
    async def test_topic_waiter_wakes_immediately_on_signal(self):
        topic = "snapshot:test:unit_single"
        waiter = worker_signals.TopicWaiter(topic)
        waiter.clear()
        task = asyncio.create_task(waiter.wait(5.0))
        await asyncio.sleep(0)
        worker_signals.wake(topic)
        self.assertTrue(await asyncio.wait_for(task, timeout=1.0))

    async def test_topic_waiter_multi_topic_wakes_on_any_topic(self):
        t1 = "snapshot:test:multi_a"
        t2 = "snapshot:test:multi_b"
        waiter = worker_signals.TopicWaiter(t1, t2)
        waiter.clear()
        task = asyncio.create_task(waiter.wait(5.0))
        await asyncio.sleep(0)
        worker_signals.wake(t2)
        self.assertTrue(await asyncio.wait_for(task, timeout=1.0))

    async def test_topic_waiter_preserves_signal_fired_between_clear_and_wait(self):
        topic = "snapshot:test:race_free"
        waiter = worker_signals.TopicWaiter(topic)
        waiter.clear()
        worker_signals.wake(topic)
        self.assertTrue(await asyncio.wait_for(waiter.wait(5.0), timeout=1.0))

    async def test_attach_listener_dispatches_pg_notify_payload(self):
        topic = "activity_cards"
        waiter = worker_signals.TopicWaiter(topic)
        waiter.clear()
        registered = {}

        class FakeDriverConn:
            async def add_listener(self, channel, cb):
                registered[channel] = cb

            async def remove_listener(self, channel, cb):
                registered.pop(channel, None)

        class FakeConn:
            async def get_raw_connection(self):
                return SimpleNamespace(driver_connection=FakeDriverConn())

        async with worker_signals.attach_listener(FakeConn()):
            self.assertIn(worker_signals.CHANNEL, registered)
            registered[worker_signals.CHANNEL](None, 123, worker_signals.CHANNEL, topic)
            self.assertTrue(await asyncio.wait_for(waiter.wait(1.0), timeout=0.5))
        self.assertNotIn(worker_signals.CHANNEL, registered)


class SchedulerOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_batches_do_not_immediately_rescan(self):
        from core.game_ratings import GameRatings
        from core.game_time_to_beat import GameTimeToBeat
        from unittest.mock import MagicMock
        factory = MagicMock()
        db = factory.return_value.__aenter__.return_value
        db.scalars = AsyncMock(return_value=[1, 2])
        with patch('core.local_authority.is_local', return_value=False):
            for service in (GameRatings(factory), GameTimeToBeat(factory)):
                for pair in [('busy', 'cached'), ('superseded', 'retry'), ('busy', 'busy')]:
                    service.run = AsyncMock(side_effect=pair)
                    self.assertFalse(await service.tick())
                service.run = AsyncMock(side_effect=['busy', 'ready'])
                self.assertTrue(await service.tick())

    async def test_game_mapping_scheduler_has_no_polling_status_reporter(self):
        self.assertFalse(hasattr(game_mapping_scheduler, "mapping_status_reporter"))

    async def test_contributor_ranks_only_checks_daily_expiry_once_per_day(self):
        calls = []

        async def fake_drain(factory=None, *, check_expiry=True):
            calls.append(check_expiry)
            return 0

        waits = 0

        async def fake_wait(self, timeout):
            nonlocal waits
            waits += 1
            if waits >= 2:
                raise asyncio.CancelledError
            return False

        with (
            patch.object(contributor_ranks, "drain", fake_drain),
            patch("core.config.settings.local_contributor_search_enabled", True),
            patch.object(worker_signals.TopicWaiter, "wait", fake_wait),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await contributor_ranks.scheduler()
        self.assertEqual(calls, [True, False])

    async def test_report_game_imdb_mapping_status_supports_once(self):
        script_path = Path(__file__).resolve().parents[2] / "scripts" / "report_game_imdb_mapping_status.py"
        spec = importlib.util.spec_from_file_location("report_game_imdb_mapping_status", script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fake_payload = {"phase": "complete", "target": 10, "available": 5}
        with (
            patch.object(mod, "read_status", AsyncMock(return_value=fake_payload)),
            patch.object(mod, "engine", SimpleNamespace(dispose=AsyncMock())),
            patch("sys.argv", ["report_game_imdb_mapping_status.py", "--once", "--path", str(Path(os.getcwd()) / ".tmp_imdb_status_test.json")]),
        ):
            tmp = Path(os.getcwd()) / ".tmp_imdb_status_test.json"
            try:
                await mod.main()
                self.assertTrue(tmp.exists())
                self.assertIn('"available": 5', tmp.read_text(encoding="utf-8"))
            finally:
                tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
