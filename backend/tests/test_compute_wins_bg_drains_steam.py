import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from core import game_company_works, game_imdb_discovery, steam, steam_cache


class BoundedDrainAndSteamEfficiencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_steam_library_passes_include_appinfo_flag(self):
        source = steam.SteamSource(None)
        source.request = AsyncMock(return_value={
            'response': {
                'game_count': 1,
                'games': [{'appid': 620, 'playtime_forever': 120, 'rtime_last_played': 1700000000}],
            }
        })
        rows = await source.library('76561198000000000', include_appinfo=False)
        source.request.assert_awaited_once_with(
            'IPlayerService/GetOwnedGames/v1/',
            steamid='76561198000000000',
            include_appinfo=0,
            include_played_free_games=1,
            skip_unvetted_apps=0,
        )
        self.assertEqual(rows[0]['app_id'], '620')
        self.assertEqual(rows[0]['name'], 'Steam 620')

    def test_progress_due_staggers_passive_sweep_but_triggers_immediately_on_change(self):
        stamp = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        interval = steam_cache.refresh_interval_for(42, '620')
        self.assertGreaterEqual(interval, timedelta(days=1))
        self.assertLess(interval, timedelta(days=1, hours=6))

        # Different apps for the same user get different intervals
        intervals = {steam_cache.refresh_interval_for(42, str(app)) for app in range(100, 120)}
        self.assertGreater(len(intervals), 1)

        row = SimpleNamespace(
            user_id=42,
            app_id='620',
            retry_at=None,
            lease_until=None,
            fetched_at=stamp - interval + timedelta(seconds=30),
            observed_playtime=120,
            observed_last_played=1700000000,
            achievement_total=51,
        )
        game = {'app_id': '620', 'playtime_minutes': 120, 'last_played': 1700000000}
        self.assertFalse(steam_cache.progress_due(row, game, stamp, total=51))

        # Playtime change triggers immediately despite stagger window
        changed_game = {'app_id': '620', 'playtime_minutes': 125, 'last_played': 1700000000}
        self.assertTrue(steam_cache.progress_due(row, changed_game, stamp, total=51))

        # Once past the staggered interval, passive sweep triggers
        row.fetched_at = stamp - interval
        self.assertTrue(steam_cache.progress_due(row, game, stamp, total=51))

    async def test_game_company_works_worker_yields_and_pauses_after_batch(self):
        service = game_company_works.GameCompanyWorks(None)
        ticks = [True] * 9
        sleeps = []

        async def fake_tick():
            if ticks:
                return ticks.pop(0)
            raise asyncio.CancelledError()

        async def fake_sleep(delay):
            sleeps.append(delay)

        service.tick = fake_tick
        with patch.object(game_company_works.asyncio, 'sleep', side_effect=fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await service.worker(index=1)

        self.assertEqual(sleeps[:8], [0.05] * 7 + [0.5])
        self.assertEqual(sleeps[8], 0.05)

    async def test_game_imdb_discovery_worker_yields_and_pauses_after_batch(self):
        service = game_imdb_discovery.GamePersonDiscovery(None, source=SimpleNamespace(), bindings=SimpleNamespace())
        ticks = [True] * 9
        sleeps = []

        async def fake_tick():
            if ticks:
                return ticks.pop(0)
            raise asyncio.CancelledError()

        async def fake_sleep(delay):
            sleeps.append(delay)

        service.tick = fake_tick
        with patch.object(game_imdb_discovery.asyncio, 'sleep', side_effect=fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await service.worker()

        self.assertEqual(sleeps[:8], [0.05] * 7 + [0.5])
        self.assertEqual(sleeps[8], 0.05)


if __name__ == '__main__':
    unittest.main()
