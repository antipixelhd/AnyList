"""Prepared series routes use local sources and current viewer/release state."""

import asyncio
import importlib
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, event, select, text

from core.config import settings
from core.movie_read_model import screen_key
from core.read_models import DocumentKey, read_document
from core import series_changes, series_read_model, series_release_index
from core.episode_release import EpisodeRelease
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
                for name in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation',
                             'mt109_movie_detail_sources',
                             'mt110_series_detail_sources', 'mt127_series_release_sources',
                             'mt150_read_model_field_scopes'):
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
        patch.object(settings, 'series_release_read_model', True).start()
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
        async with self.Session() as db:
            release = await read_document(db, series_release_index.key(self.series_id), allow_stale=False)
            self.assertEqual(release.revision, 1)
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
        await self.get('/seasons')
        statements = []

        def capture(conn, cursor, statement, params, context, executemany):
            if statement.lstrip().startswith(('SELECT', 'WITH')):
                statements.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
        try:
            with patch.object(settings, 'series_release_read_model', False):
                previous = await self.get('?episodes=false')
                previous_seasons = await self.get('/seasons')
            reference = list(statements)
            statements.clear()
            overview = await self.get('?episodes=false')
            seasons = await self.get('/seasons')
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
        self.assertGreaterEqual(sum('media.show_id =' in sql for sql in reference), 2)
        self.assertFalse(any('media.show_id =' in sql or 'FROM shows' in sql for sql in statements))
        self.assertEqual(len(reference) - len(statements), 3)
        self.assertEqual(previous, overview)
        self.assertEqual(previous_seasons, seasons)
        self.assertEqual(overview['series_airing']['air_date'], future)
        self.assertEqual(overview['progress_positions'], ['S1E1', 'S9E1'])

    async def test_prepared_release_crosses_airtime_and_date_boundaries_without_publication(self):
        today = datetime.now(timezone.utc).date()
        base = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
        async with self.Session.begin() as db:
            media = await db.get(Media, self.series_id)
            media.status = 'Continuing'
            media.tmdb_data = {**media.tmdb_data, 'seasons': [
                {'season_number': 1, 'episode_count': 2, 'air_date': '2024-01-01'},
                {'season_number': 2, 'episode_count': 1, 'air_date': today.isoformat()}]}
            media.tvdb_air_schedule = {'time': '16:00', 'zone': 'UTC', 'weekdays': [(today.weekday() - 1) % 7]}
            episode = await db.get(Media, self.first_id)
            episode.release_date = today.isoformat()
            episode.season_number = 2
            scheduled = await db.scalar(select(Media).where(Media.tvdb_id == 7522))
            scheduled.season_number = 1
            scheduled.release_date = (today - timedelta(days=1)).isoformat()
        moments = (base - timedelta(hours=9), base - timedelta(hours=7), base)
        expected = [[], ['S1E1'], ['S1E1', 'S2E1']]
        for instant, positions in zip(moments, expected, strict=True):
            def clock(schedule):
                return EpisodeRelease(schedule, today=instant.date(), now=instant)

            with (patch('core.tracking_metadata.EpisodeRelease', side_effect=clock),
                  patch('core.series_read_model.EpisodeRelease', side_effect=clock),
                  patch.object(series_release_index, 'EpisodeRelease', side_effect=clock)):
                self.assertEqual((await self.get('?episodes=false'))['progress_positions'], positions)
                self.assertEqual((await self.get('/seasons'))['progress_positions'], positions)
        async with self.Session() as db:
            document = await read_document(db, series_release_index.key(self.series_id), allow_stale=False)
            self.assertEqual(document.revision, 1)
            self.assertEqual(len(document.payload['transitions']), 2)

    async def test_overview_co_loads_distinct_release_and_related_keys(self):
        from core import related_read_model

        with patch.object(settings, 'related_detail_read_model', True):
            expected = await self.get('?episodes=false')
            with (patch.object(related_read_model, 'schedule', side_effect=AssertionError('Related document was missed')),
                  patch('core.tracking_metadata.released_episodes', side_effect=AssertionError('Release index was missed'))):
                self.assertEqual(await self.get('?episodes=false'), expected)
        self.assertEqual(expected['progress_positions'], ['S1E1'])

    async def test_show_rebind_and_episode_correction_invalidate_current_release_and_seasons(self):
        await self.get('/seasons')
        async with self.Session.begin() as db:
            old_show = await db.get(Show, self.show_id)
            old_show.tvdb_id = None
            await db.flush()
            replacement = Show(tvdb_id=44321, title='Corrected binding', canonical_source='tvdb')
            db.add(replacement)
            await db.flush()
            replacement_id = replacement.id
            episode = await db.get(Media, self.first_id)
            episode.show_id = replacement_id
            episode.episode_number = 7
        async with self.Session() as db:
            self.assertIsNone(await read_document(db, series_release_index.key(self.series_id), allow_stale=False))
        self.assertEqual((await self.get('?episodes=false'))['progress_positions'], ['S1E7'])
        corrected = (await self.get('/seasons'))['seasons'][1]['episodes']
        self.assertEqual([(row['id'], row['episode_number'], row['watched']) for row in corrected], [(self.first_id, 7, True)])
        async with self.Session.begin() as db:
            document = await read_document(db, series_release_index.key(self.series_id), allow_stale=False)
            self.assertEqual(document.payload['show'], replacement_id)
            episode = await db.get(Media, self.first_id)
            episode.release_date = '2099-01-01'
        self.assertEqual((await self.get('/seasons'))['progress_positions'], [])
        async with self.Session.begin() as db:
            await db.execute(delete(Media).where(Media.id == self.first_id))
        self.assertEqual((await self.get('/seasons'))['seasons'][1]['episodes'], [])

    async def test_release_publish_rejects_a_concurrent_source_change(self):
        started = asyncio.Event()
        resume = asyncio.Event()
        original = series_release_index.observe_sources

        async def hold(*args):
            observed = await original(*args)
            started.set()
            await resume.wait()
            return observed

        with patch.object(series_release_index, 'observe_sources', side_effect=hold):
            builder = asyncio.create_task(series_release_index._run_build(self.engine, self.series_id))
            try:
                await asyncio.wait_for(started.wait(), 3)
                self.assertFalse(await series_release_index.build(self.engine, self.series_id))
                async with self.Session.begin() as db:
                    episode = await db.get(Media, self.first_id)
                    episode.release_date = '2099-01-01'
            finally:
                resume.set()
            await asyncio.wait_for(builder, 5)
        async with self.Session() as db:
            self.assertIsNone(await read_document(db, series_release_index.key(self.series_id), allow_stale=False))
        self.assertEqual((await self.get('/seasons'))['progress_positions'], [])

    async def test_partial_season_bundle_reloads_parent_and_episodes_after_concurrent_move(self):
        await self.get('/seasons')
        async with self.Session.begin() as db:
            await db.execute(text("DELETE FROM read_model_documents WHERE namespace='series_season' "
                                  "AND identity=:show AND variant='2'"), {'show': str(self.show_id)})
        original = series_read_model.prepared_seasons

        async def move_after_selection(*args):
            bundle = await original(*args)
            self.assertFalse(bundle[2])
            self.assertIn(1, bundle[1])
            async with self.Session.begin() as db:
                media = await db.get(Media, self.series_id)
                media.tmdb_data = {**media.tmdb_data, 'seasons': [
                    {'season_number': 1, 'episode_count': 0, 'name': 'Corrected first season'},
                    {'season_number': 2, 'episode_count': 2}]}
                moved = await db.get(Media, self.first_id)
                moved.season_number = 2
                moved.episode_number = 2
            return bundle

        with patch.object(series_read_model, 'prepared_seasons', side_effect=move_after_selection):
            corrected = await self.get('/seasons')
        first, second = corrected['seasons']
        self.assertEqual(first['name'], 'Corrected first season')
        self.assertEqual(first['episodes'], [])
        self.assertEqual(corrected['progress_positions'], ['S2E2'])
        self.assertEqual([(row['id'], row['watched']) for row in second['episodes'] if row['watched']], [(self.first_id, True)])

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

    async def test_episode_stills_reuse_verified_absence_and_update_season_when_available(self):
        from core import episode_stills

        # Materialize season read models before still resolution.
        initial_seasons = await self.get('/seasons')
        season1 = next(s for s in initial_seasons['seasons'] if s['season_number'] == 1)
        self.assertIsNone(season1['episodes'][0]['image'])
        with (patch('core.settings_store.get_user_tvdb_key', AsyncMock(return_value='test-key')),
              patch('core.tvdb.get_series_episodes', AsyncMock(return_value=[
                  {'id': 7521, 'image': None},
                  {'id': 7522, 'image': 'https://artworks.thetvdb.com/s2e1.jpg'},
              ])) as provider):
            first = (await self.get('/episode-images'))['images']
            self.assertEqual(list(first.values()), ['https://artworks.thetvdb.com/s2e1.jpg'])
            # Repeat visit reuses verified absence for episode 1 with zero provider calls.
            self.assertEqual(await self.get('/episode-images'), {'images': {}})
            provider.assert_awaited_once()
        # Expire episode 1's verified absence and supply a newly available still.
        async with self.Session.begin() as db:
            snap = await db.scalar(select(MetadataSnapshot).where(
                MetadataSnapshot.provider == episode_stills.PROVIDER,
                MetadataSnapshot.kind == episode_stills.KIND,
                MetadataSnapshot.external_id == str(self.series_id),
            ))
            self.assertIn(str(self.first_id), snap.coverage['absent'])
            snap.coverage = {**snap.coverage, 'absent': {str(self.first_id): {'tvdb': 1}}}
        with (patch('core.settings_store.get_user_tvdb_key', AsyncMock(return_value='test-key')),
              patch('core.tvdb.get_series_episodes', AsyncMock(return_value=[
                  {'id': 7521, 'image': 'https://artworks.thetvdb.com/s1e1-new.jpg'},
              ])) as provider):
            recovered = (await self.get('/episode-images'))['images']
            self.assertEqual(recovered, {str(self.first_id): 'https://artworks.thetvdb.com/s1e1-new.jpg'})
            provider.assert_awaited_once()
        # Season 1 read model became stale immediately upon episode.poster_path update.
        self.assertTrue((await self.season_document(1)).stale)
        updated_seasons = await self.get('/seasons')
        updated_s1 = next(s for s in updated_seasons['seasons'] if s['season_number'] == 1)
        self.assertEqual(updated_s1['episodes'][0]['image'],
                         'https://artworks.thetvdb.com/s1e1-new.jpg')
        self.assertFalse((await self.season_document(1)).stale)

    async def test_episode_stills_cooldown_and_personal_key_isolation(self):
        import httpx
        from core import episode_stills
        from models import UserSettings

        req = httpx.Request('GET', 'https://api4.thetvdb.com/v4/series/44321/episodes/official')
        rate_limit = httpx.HTTPStatusError('429', request=req,
            response=httpx.Response(429, headers={'Retry-After': '180'}, request=req))
        # Shared server key hits 429 -> records shared cooldown, not verified absence.
        with (patch('core.settings_store.get_user_tvdb_key', AsyncMock(return_value='server-key')),
              patch('core.tvdb.get_series_episodes', AsyncMock(side_effect=rate_limit)) as provider):
            self.assertEqual(await self.get('/episode-images'), {'images': {}})
            # Repeat visit skips provider during cooldown.
            self.assertEqual(await self.get('/episode-images'), {'images': {}})
            provider.assert_awaited_once()
        async with self.Session() as db:
            snap = await db.scalar(select(MetadataSnapshot).where(
                MetadataSnapshot.provider == episode_stills.PROVIDER,
                MetadataSnapshot.kind == episode_stills.KIND,
                MetadataSnapshot.external_id == str(self.series_id),
            ))
            self.assertIn('tvdb', snap.coverage['cooldown'])
            self.assertEqual(snap.coverage['absent'], {})
        # A viewer with a personal TVDB key is isolated from the shared server cooldown.
        async with self.Session.begin() as db:
            db.add(UserSettings(user_id=self.user_id, tvdb_api_key='personal-key'))
        with (patch('core.settings_store.get_user_tvdb_key', AsyncMock(return_value='personal-key')),
              patch('core.tvdb.get_series_episodes', AsyncMock(return_value=[
                  {'id': 7521, 'image': 'https://artworks.thetvdb.com/personal.jpg'},
              ])) as provider):
            found = (await self.get('/episode-images'))['images']
            self.assertEqual(found, {str(self.first_id): 'https://artworks.thetvdb.com/personal.jpg'})
            provider.assert_awaited_once()
