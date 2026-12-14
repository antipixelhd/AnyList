"""Focused checks for episode-still absence TTLs, cooldown parsing, and partial TMDB failures."""
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

os.environ.setdefault('SECRET_KEY', 'local-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from core import episode_stills
from models.base import MediaType


class EpisodeStillPolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_absence_ttl_is_release_sensitive(self):
        now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
        active = SimpleNamespace(status='Returning Series', tmdb_data={})
        ended = SimpleNamespace(status='Ended', tmdb_data={})
        recent = SimpleNamespace(release_date='2026-12-10')
        unknown = SimpleNamespace(release_date=None)
        older = SimpleNamespace(release_date='2026-01-01')

        self.assertEqual(episode_stills.absence_ttl(active, recent, now), episode_stills.RECENT_ABSENCE_TTL)
        self.assertEqual(episode_stills.absence_ttl(active, unknown, now), episode_stills.RECENT_ABSENCE_TTL)
        self.assertEqual(episode_stills.absence_ttl(active, older, now), episode_stills.OLDER_ABSENCE_TTL)
        self.assertEqual(episode_stills.absence_ttl(ended, recent, now), episode_stills.OLDER_ABSENCE_TTL)

    def test_error_cooldown_parses_and_clamps_retry_after(self):
        req = httpx.Request('GET', 'https://api.themoviedb.org/3/tv/1/season/1')
        too_short = httpx.HTTPStatusError('429', request=req,
            response=httpx.Response(429, headers={'Retry-After': '5'}, request=req))
        valid = httpx.HTTPStatusError('429', request=req,
            response=httpx.Response(429, headers={'Retry-After': '180'}, request=req))
        too_long = httpx.HTTPStatusError('503', request=req,
            response=httpx.Response(503, headers={'Retry-After': '99999'}, request=req))
        unauth = httpx.HTTPStatusError('401', request=req, response=httpx.Response(401, request=req))

        self.assertEqual(episode_stills.error_cooldown_seconds(too_short), episode_stills.MIN_RETRY_AFTER)
        self.assertEqual(episode_stills.error_cooldown_seconds(valid), 180)
        self.assertEqual(episode_stills.error_cooldown_seconds(too_long), episode_stills.MAX_RETRY_AFTER)
        self.assertEqual(episode_stills.error_cooldown_seconds(unauth), episode_stills.AUTH_COOLDOWN)
        self.assertEqual(episode_stills.error_cooldown_seconds(TimeoutError()), episode_stills.DEFAULT_COOLDOWN)

    async def test_tmdb_partial_season_failure_does_not_mark_failed_season_absent(self):
        media = SimpleNamespace(id=10, media_type=MediaType.series, tmdb_id=500, tvdb_id=None,
            status='Returning Series', tmdb_data={'tracking_catalogue_provider': 'tmdb'})
        ep_ok = SimpleNamespace(id=1, tvdb_id=None, season_number=1, episode_number=1,
            poster_path=None, release_date='2026-12-10')
        ep_fail = SimpleNamespace(id=2, tvdb_id=None, season_number=2, episode_number=1,
            poster_path=None, release_date='2026-12-10')
        db = SimpleNamespace(commit=AsyncMock())
        saved = {}

        async def capture_save(_db, _media_id, _stamp, *, found_ids, new_absent, new_cooldowns):
            saved.update(found=found_ids, absent=new_absent, cooldowns=new_cooldowns)

        async def fake_season(_tmdb_id, number, api_key=None):
            if number == 1:
                return {'episodes': [{'episode_number': 1, 'still_path': None}]}
            raise TimeoutError('tmdb timeout')

        with (patch.object(episode_stills, '_save_state', side_effect=capture_save),
              patch('core.tmdb.get_season', side_effect=fake_season)):
            images = await episode_stills.resolve_missing_stills(
                db, media, [ep_ok, ep_fail], viewer=None, tvdb_id=None,
                get_tvdb_key=AsyncMock(return_value=None),
                get_tmdb_key=AsyncMock(return_value='tmdb-key'),
                now=datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(images, {})
        self.assertIn('1', saved['absent'])
        self.assertNotIn('2', saved['absent'])
        self.assertIn('tmdb', saved['cooldowns'])

    async def test_tvdb_incomplete_pagination_does_not_cache_negative_absence(self):
        media = SimpleNamespace(id=11, media_type=MediaType.series, tmdb_id=None, tvdb_id=777,
            status='Ended', tmdb_data={'tracking_catalogue_provider': 'tvdb'})
        ep_missing = SimpleNamespace(id=99, tvdb_id=5099, season_number=2, episode_number=5,
            poster_path=None, release_date='2020-01-01')
        db = SimpleNamespace(commit=AsyncMock())
        saved = {}

        async def capture_save(_db, _media_id, _stamp, *, found_ids, new_absent, new_cooldowns):
            saved.update(found=found_ids, absent=new_absent, cooldowns=new_cooldowns)

        async def fake_tvdb_get(_path, _api_key, params=None, cache_ttl=None):
            # Incomplete page: advertises total_items=2 with only 1 episode returned.
            return {
                'data': {'episodes': [{'id': 5001, 'seasonNumber': 1, 'number': 1}]},
                'links': {'next': None, 'total_items': 2},
            }

        with (patch.object(episode_stills, '_load_state', AsyncMock(return_value=({}, {}))),
              patch.object(episode_stills, '_viewer_key_scopes', AsyncMock(return_value=('tvdb', 'tmdb'))),
              patch.object(episode_stills, '_save_state', side_effect=capture_save),
              patch('core.tvdb._get', side_effect=fake_tvdb_get)):
            images = await episode_stills.resolve_missing_stills(
                db, media, [ep_missing], viewer=None, tvdb_id=777,
                get_tvdb_key=AsyncMock(return_value='tvdb-key'),
                get_tmdb_key=AsyncMock(return_value=None),
                now=datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(images, {})
        self.assertEqual(saved['absent'], {})
        self.assertIn('tvdb', saved['cooldowns'])
