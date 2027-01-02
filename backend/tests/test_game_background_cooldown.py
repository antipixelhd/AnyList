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

    def test_forbidden_retry_state_escalates_after_two_forbidden_responses(self):
        error1, delay1 = game_background._forbidden_retry_state(None, "forbidden")
        self.assertEqual(error1, "forbidden")
        self.assertEqual(delay1, 6 * 3600)

        error2, delay2 = game_background._forbidden_retry_state(error1, "forbidden")
        self.assertEqual(error2, "forbidden:backoff")
        self.assertEqual(delay2, 30 * 86400)

        error3, delay3 = game_background._forbidden_retry_state(error2, "forbidden")
        self.assertEqual(error3, "forbidden:backoff")
        self.assertEqual(delay3, 30 * 86400)

        rate_err, rate_delay = game_background._forbidden_retry_state("forbidden", "rate_limited", 120)
        self.assertEqual(rate_err, "rate_limited")
        self.assertEqual(rate_delay, 300)

    async def test_contributor_defers_imdb_person_when_disabled(self):
        service = game_background.GameBackground.__new__(game_background.GameBackground)
        item = MagicMock(kind="person", native="nm10392100", entity_id=1)
        with patch.object(game_background.settings, "game_background_imdb_person_enabled", False):
            deadline = await service.contributor(item)
        self.assertGreater((deadline - game_background.now()).total_seconds(), 29 * 86400)


if __name__ == "__main__":
    unittest.main()
