"""Prepared series routes use local sources and current viewer/release state."""

import importlib
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations

from core.config import settings
from core.movie_read_model import screen_key
from core.read_models import DocumentKey, read_document
from models import Media, MediaType, Show, WatchEvent
import test_statistics_pg as fixture


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class SeriesReadModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)

        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for name in ('mt108_read_model_foundation', 'mt109_movie_detail_sources',
                             'mt110_series_detail_sources'):
                    importlib.import_module('migrations.versions.' + name).upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        async with self.Session.begin() as db:
            show = Show(tvdb_id=44321, title='Native series', canonical_source='tvdb')
            db.add(show)
            await db.flush()
            self.show_id = show.id
            data = {'tracking_catalogue_provider': 'tvdb', 'tracking_episode_ids': [7521, 7522],
                    'tracking_catalogue_refreshed_at': datetime.now(timezone.utc).isoformat(),
                    'tracking_episode_details_version': 1,
                    'seasons': [{'season_number': n, 'episode_count': 1} for n in (0, 1, 2)]}
            series = Media(media_type=MediaType.series, tvdb_id=44321, title=show.title, status='Ended',
                           overview='Local synopsis', poster_path='/series.jpg', tmdb_data=data)
            first = Media(media_type=MediaType.episode, tvdb_id=7521, title='Episode one', show_id=show.id,
                          season_number=1, episode_number=1, release_date='2024-02-29')
            second = Media(media_type=MediaType.episode, tvdb_id=7522, title='Episode two', show_id=show.id,
                           season_number=2, episode_number=1)
            db.add_all([series, first, second])
            await db.flush()
            self.series_id, self.first_id = series.id, first.id
            db.add(WatchEvent(user_id=self.user_id, media_id=first.id, completed=True))
        self.addCleanup(patch.stopall)
        patch.object(settings, 'series_detail_read_model', True).start()
        self.path = f'/tracking/title/{self.series_id}'

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def get(self, suffix):
        return (await self.client.get(self.path + suffix)).raise_for_status().json()

    async def season_document(self, number):
        key = DocumentKey('series_season', str(self.show_id), str(number), 1)
        async with self.Session() as db:
            return await read_document(db, key)

    async def test_cold_and_warm_routes_match_and_viewer_history_stays_private(self):
        with patch.object(settings, 'series_detail_read_model', False):
            original = await self.get('?episodes=false')
            original_seasons = await self.get('/seasons')
        self.assertEqual(await self.get('?episodes=false'), original)
        self.assertEqual(await self.get('/seasons'), original_seasons)
        with (patch('core.media_details._work_credits', side_effect=AssertionError('Warm credits were rebuilt')),
              patch('core.series_read_model._episode_rows', side_effect=AssertionError('Warm season was rebuilt'))):
            self.assertEqual(await self.get('?episodes=false'), original)
            self.assertEqual(await self.get('/seasons'), original_seasons)
        self.assertIsNone(await self.season_document(0))
        payload = (await self.season_document(1)).payload['episodes'][0]
        self.assertEqual(payload['air_date'], '2024-02-29')
        self.assertNotIn('watched', payload)
        self.assertTrue(original_seasons['seasons'][1]['episodes'][0]['watched'])
        self.viewer = None
        self.assertFalse((await self.get('/seasons'))['seasons'][1]['episodes'][0]['watched'])

    async def test_clock_only_check_keeps_documents_and_late_still_refreshes_one_season(self):
        await self.get('?episodes=false')
        await self.get('/seasons')
        async with self.Session.begin() as db:
            series = await db.get(Media, self.series_id)
            series.tmdb_data = {**series.tmdb_data, 'tracking_catalogue_refreshed_at': datetime.now(timezone.utc).isoformat()}
            episode = await db.get(Media, self.first_id)
            episode.poster_path = '/late.jpg'
        async with self.Session() as db:
            document = await read_document(db, screen_key(self.series_id, MediaType.series))
            self.assertFalse(document.stale)
        self.assertTrue((await self.season_document(1)).stale)
        self.assertFalse((await self.season_document(2)).stale)
        seasons = (await self.get('/seasons'))['seasons']
        self.assertEqual(seasons[1]['episodes'][0]['image'], '/late.jpg')
        self.assertIsNone(seasons[2]['episodes'][0]['air_date'])
        self.assertEqual((await self.season_document(1)).revision, 2)
        self.assertEqual((await self.season_document(2)).revision, 1)
