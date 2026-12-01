"""Prepared series routes use local sources and current viewer/release state."""

import importlib
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select

from core.config import settings
from core.movie_read_model import screen_key
from core.read_models import DocumentKey, read_document
from core import series_changes
from core.tracking_episode_persistence import reconcile_native_episodes
from dependencies import get_current_user
from models import CatalogueEntity, CatalogueLegacyLink, Media, MediaTranslation, MediaType, Show, WatchEvent
from models.catalogue import MetadataSnapshot
from models.episode_order import EpisodeOrderMapping, ShowEpisodePosition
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
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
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

    async def test_season_response_preserves_progress_for_imports_outside_visible_seasons(self):
        async with self.Session.begin() as db:
            series = await db.get(Media, self.series_id)
            imported = Media(media_type=MediaType.episode, title='Imported episode', show_id=self.show_id,
                season_number=9, episode_number=1, release_date='2024-01-01')
            db.add(imported)
            await db.flush()
            series.tmdb_data = {**series.tmdb_data, 'tracking_import_episode_media_ids': [imported.id]}
        overview = await self.get('?episodes=false')
        seasons = await self.get('/seasons')
        self.assertEqual(overview['progress_positions'], ['S1E1', 'S9E1'])
        self.assertEqual(seasons['progress_positions'], overview['progress_positions'])
        self.assertNotIn(9, [row['season_number'] for row in seasons['seasons']])

    async def test_active_overview_uses_one_release_query_for_airing_and_complete_progress(self):
        future = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
        async with self.Session.begin() as db:
            series = await db.get(Media, self.series_id)
            series.status = 'Continuing'
            series.tmdb_data = {**series.tmdb_data, 'seasons': [
                {'season_number': 1, 'episode_count': 2, 'air_date': '2024-01-01'}],
                'tracking_episode_ids': [7521, 7523]}
            db.add_all((
                Media(media_type=MediaType.episode, title='Upcoming', tvdb_id=7523, show_id=self.show_id,
                      season_number=1, episode_number=2, release_date=future),
                Media(media_type=MediaType.episode, title='Imported', show_id=self.show_id,
                      season_number=9, episode_number=1, tmdb_data={'tracking_import_released': True}),
            ))
        await self.get('?episodes=false')
        releases = []

        def capture(conn, cursor, statement, params, context, executemany):
            if 'media.show_id =' in statement:
                releases.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
        try:
            overview = await self.get('?episodes=false')
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
        self.assertEqual(len(releases), 1)
        self.assertEqual(overview['series_airing']['air_date'], future)
        self.assertEqual(overview['progress_positions'], ['S1E1', 'S9E1'])

    async def test_image_read_requests_only_missing_stills_from_current_catalogue(self):
        async with self.Session.begin() as db:
            episode = await db.get(Media, self.first_id)
            episode.tmdb_data = {'still_path': '/existing.jpg'}
        with (patch('core.settings_store.get_user_tvdb_key', return_value='test-key'),
              patch('core.tvdb.get_series_episodes', return_value=[
                  {'id': 7521, 'image': 'https://artworks.thetvdb.com/replacement.jpg'},
                  {'id': 7522, 'image': 'https://artworks.thetvdb.com/missing.jpg'},
              ]) as provider):
            images = (await self.get('/episode-images'))['images']
            self.assertEqual(list(images.values()), ['https://artworks.thetvdb.com/missing.jpg'])
            self.assertEqual(await self.get('/episode-images'), {'images': {}})
            provider.assert_awaited_once()
        async with self.Session() as db:
            episode = await db.get(Media, self.first_id)
            self.assertIsNone(episode.poster_path)
            self.assertEqual(episode.tmdb_data['still_path'], '/existing.jpg')

    async def test_primary_readiness_uses_existing_native_order_despite_a_legacy_marker(self):
        async with self.Session.begin() as db:
            series = await db.get(Media, self.series_id)
            series.tmdb_id = 42442
            series.tmdb_data = {**series.tmdb_data, 'tracking_catalogue_provider': 'tmdb'}
            work = CatalogueEntity(kind='series', name=series.title, field_sources={'name':'tmdb'})
            db.add(work)
            await db.flush()
            db.add(CatalogueLegacyLink(media_id=series.id, entity_id=work.id))
            db.add(MetadataSnapshot(provider='tvdb', kind='series', external_id='44321', entity_id=work.id,
                expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).replace(tzinfo=None), payload={},
                coverage={'detail_credits_version':3,'detail_credit_groups':['cast','crew','organizations']}))
        first = await self.get('?episodes=false')
        warm = await self.get('?episodes=false')
        for result in (first, warm):
            self.assertFalse(result['primary_status']['pending'])
            self.assertFalse(result['credits_pending'])

    async def test_native_refresh_moves_watched_identity_and_retires_confirmed_removal(self):
        await self.get('/seasons')
        raw = {'id': 44321, 'status': {'name': 'Ended'}, 'seasons': [
            {'number': number, 'type': {'type': 'official'}} for number in (0, 1, 2)]}
        rows = [
            {'id': 8000, 'seasonNumber': 0, 'number': 1, 'name': 'Special'},
            {'id': 7523, 'seasonNumber': 1, 'number': 1, 'name': 'New episode'},
            {'id': 7521, 'seasonNumber': 2, 'number': 2, 'name': 'Moved episode', 'aired': '2099-12-01',
             'image': '/late.jpg'},
        ]
        with (patch('core.settings_store.get_user_tvdb_key', AsyncMock(return_value='fixture')),
              patch('core.tvdb.get_series', AsyncMock(return_value=raw)),
              patch('core.tvdb.get_series_episodes', AsyncMock(side_effect=[TimeoutError(), rows]))):
            self.assertEqual((await self.client.post(self.path + '/refresh-episodes')).status_code, 502)
            self.assertEqual((await self.get('/seasons'))['seasons'][1]['episodes'][0]['id'], self.first_id)
            response = await self.client.post(self.path + '/refresh-episodes')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'episodes': 2})
        data = await self.get('/seasons')
        specials, first, second = data['seasons']
        self.assertEqual(specials['episode_count'], 1)
        self.assertEqual(specials['episodes'], [])
        self.assertIsNone(first['episodes'][0]['air_date'])
        moved = second['episodes'][0]
        self.assertEqual((moved['id'], moved['episode_number'], moved['air_date']), (self.first_id, 2, '2099-12-01'))
        self.assertTrue(moved['watched'])
        self.assertFalse(moved['released'])
        self.assertTrue(moved['image'].endswith('/late.jpg'))
        async with self.Session() as db:
            retired = await db.scalar(select(Media).where(Media.tvdb_id == 7522))
            self.assertIsNone(retired.season_number)
            self.assertEqual(retired.tmdb_data['tracking_last_native_position'], [2, 1])

    async def test_tmdb_renumbering_keeps_alternate_order_identity(self):
        async with self.Session.begin() as db:
            show = Show(tmdb_id=42441, canonical_source='tmdb', title='Alternate order')
            db.add(show)
            await db.flush()
            episodes = [Media(media_type=MediaType.episode, title=f'Episode {n}', show_id=show.id,
                tmdb_id=1230 + n, season_number=1, episode_number=n) for n in (1, 2)]
            db.add_all(episodes)
            await db.flush()
            db.add(WatchEvent(user_id=self.user_id, media_id=episodes[0].id, completed=True))
            for n in (1, 2):
                db.add(EpisodeOrderMapping(series_tmdb_id=42441, tmdb_season_number=1, tmdb_episode_number=n,
                    tmdb_episode_id=1230 + n, tvdb_id=630 + n, tvdb_season_number=3, tvdb_episode_number=n))
                db.add(ShowEpisodePosition(series_tmdb_id=42441, order_key='tvdb:dvd', display_season=3,
                    display_episode=n, tmdb_episode_id=1230 + n, tmdb_season_number=1, tmdb_episode_number=n))
            await db.flush()
            await reconcile_native_episodes(db, show, 'tmdb', [(1, {'id': 1231, 'episode_number': 2}),
                (1, {'id': 1232, 'episode_number': 1})], [1231, 1232])
            self.assertEqual((episodes[0].tmdb_id, episodes[0].episode_number), (1231, 2))
            self.assertEqual(await db.scalar(select(WatchEvent.media_id).where(
                WatchEvent.media_id == episodes[0].id)), episodes[0].id)
            self.assertEqual((await db.scalar(select(ShowEpisodePosition).where(
                ShowEpisodePosition.display_episode == 1))).tmdb_episode_number, 2)
            self.assertEqual((await db.scalar(select(EpisodeOrderMapping).where(
                EpisodeOrderMapping.tvdb_id == 631))).tmdb_episode_number, 2)

    async def test_tvdb_cursor_rejects_partial_pages_and_coalesces_replayed_updates(self):
        now = datetime.now(timezone.utc)
        stamp = int(now.timestamp()) - 90
        event = {'recordId': 7521, 'timeStamp': stamp, 'methodInt': 2}
        with patch('core.tvdb.episode_update_page', AsyncMock(side_effect=[([event], 1, 2), TimeoutError()])):
            with self.assertRaises(TimeoutError):
                async with self.Session.begin() as db:
                    await series_changes.poll_tvdb(db, 'fixture', now)
        async with self.Session() as db:
            cursor = await db.scalar(series_changes._snapshot(series_changes._CURSOR, 'tvdb', 'series'))
            self.assertIsNone(cursor)
        with (patch('core.tvdb.episode_update_page', AsyncMock(side_effect=[
                    ([event], 1, 2), ([event], None, 2), ([event], None, 1)])),
              patch('core.tvdb.get_episode_update', AsyncMock(return_value={'id': 7521, 'seriesId': 44321})) as detail):
            async with self.Session.begin() as db:
                self.assertEqual(await series_changes.poll_tvdb(db, 'fixture', now), 1)
            async with self.Session.begin() as db:
                self.assertEqual(await series_changes.poll_tvdb(db, 'fixture', now + timedelta(seconds=10)), 0)
            detail.assert_awaited_once_with(7521, 'fixture')
        async with self.Session() as db:
            job = await db.scalar(series_changes._snapshot(series_changes._QUEUE, 'tracking', self.series_id))
            self.assertEqual(job.coverage, {'native': True})

    async def test_tmdb_feed_updates_stored_locale_without_changing_native_numbering(self):
        now = datetime.now(timezone.utc)
        async with self.Session.begin() as db:
            series = await db.get(Media, self.series_id)
            series.tmdb_id = 42442
            series.tmdb_data = {**series.tmdb_data, 'tracking_tmdb_overview': 'Local synopsis'}
            db.add(MediaTranslation(media_id=series.id, language='de-DE', overview='Vorher'))
            await series_changes._enqueue(db, {self.series_id}, {'native': True})
        poll = {'page': 1, 'total_pages': 1, 'results': [{'id': 42442}, {'id': 245025}]}
        with patch('core.tmdb.series_change_page', AsyncMock(return_value=poll)):
            async with self.Session.begin() as db:
                self.assertEqual(await series_changes.poll_tmdb(db, 'fixture', now), 1)
        history = {'changes': [{'key': 'overview', 'items': []}]}
        with (patch('core.tmdb.get_show_light', AsyncMock(side_effect=[
                    {'id': 42442, 'overview': 'Corrected overview'}, {'id': 42442, 'overview': 'Danach'}])) as details,
              patch('core.tmdb.series_change_history', AsyncMock(return_value=history)),
              patch('core.series_changes.hydrate_tracking_episodes', AsyncMock(side_effect=TimeoutError()))):
            async with self.Session.begin() as db:
                await series_changes._drain_one(db, 'fixture', 'tvdb-fixture', now)
            self.assertEqual([call.kwargs['language'] for call in details.await_args_list], [None, 'de-DE'])
        self.assertEqual((await self.get('?episodes=false'))['overview'], 'Corrected overview')
        async with self.Session() as db:
            localized = await db.scalar(select(MediaTranslation).where(MediaTranslation.media_id == self.series_id))
            self.assertEqual(localized.overview, 'Danach')
            job = await db.scalar(series_changes._snapshot(series_changes._QUEUE, 'tracking', self.series_id))
            self.assertEqual(job.coverage, {'native': True})
            self.assertEqual(job.error_code, 'TimeoutError')
