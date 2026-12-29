import asyncio
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1:5432/anylist_test")

from core import game_background


class FakeProviderError(Exception):
    def __init__(self, code: str, retry_after: int = 0):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class GameBackgroundCooldownTests(unittest.IsolatedAsyncioTestCase):
    async def test_forbidden_sets_provider_cooldown_and_scheduler_honors_it(self):
        service = game_background.GameBackground.__new__(game_background.GameBackground)
        service._consecutive_provider_errors = 0
        service._provider_cooldown_until = 0.0

        # Simulate a forbidden error setting cooldown > 250s
        service._consecutive_provider_errors += 1
        cooldown = min(3600, 300 * (2 ** min(4, service._consecutive_provider_errors - 1)))
        service._provider_cooldown_until = time.monotonic() + cooldown

        sleep_calls: list[float] = []

        async def fake_sleep(delay: float):
            sleep_calls.append(delay)
            raise asyncio.CancelledError()

        fake_waiter = MagicMock()
        fake_waiter.clear = MagicMock()
        fake_waiter.wait = AsyncMock(side_effect=AssertionError("waiter.wait must not bypass cooldown"))

        with (
            patch.object(game_background, "GameBackground", return_value=service),
            patch.object(game_background.settings, "game_background_mapper_enabled", True),
            patch("core.worker_signals.TopicWaiter", return_value=fake_waiter),
            patch("core.worker_signals.event_for", return_value=MagicMock()),
            patch.object(service, "close", AsyncMock()),
            patch.object(game_background.asyncio, "sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await game_background.scheduler()

        self.assertEqual(len(sleep_calls), 1)
        self.assertGreater(sleep_calls[0], 250.0)
        self.assertLessEqual(sleep_calls[0], 300.0)


if __name__ == "__main__":
    unittest.main()
