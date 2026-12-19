"""Exercise prepared movie membership through the actual profile list routes."""

import asyncio
import importlib
import unittest
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, select, text, update

from core import profile_list_read_model, read_models, screen_list
from core.game_access import approved_games_viewer
from dependencies import get_current_user
from models import GlobalSettings, Media, MediaType, TrackedEntry, UserProfileData, WatchEvent
from models.base import PrivacyLevel
from models.catalogue import CatalogueEntity
from models.games import GameChildState, GameEntry, GameFavorite
from models.tracking import MediaFavorite
from routers.games import router as games_router
import test_statistics_pg as fixture


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class ProfileListReadModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)

        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for revision in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation',
                                 'mt116_movie_list_read_model', 'mt117_profile_list_inputs',
                                 'mt118_profile_placement_sources', 'mt148_read_model_push_all',
                                 'mt134_movie_list_facts', 'mt135_game_list_facts'):
                    importlib.import_module(f'migrations.versions.{revision}').upgrade()
                self.assertEqual(conn.scalar(text("""SELECT count(*) FROM pg_trigger t JOIN pg_class c
                    ON c.oid=t.tgrelid WHERE c.relnamespace = to_regnamespace(current_schema())
                      AND t.tgname LIKE 'capture_placement_%' AND t.tgenabled <> 'D'""")), 0)
                importlib.import_module('migrations.versions.mt118_profile_placement_sources').activate_capture()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        activation = patch.object(profile_list_read_model, 'enabled', return_value=True)
        activation.start()
        self.addCleanup(activation.stop)
        self.root = f'/tracking/profile/{self.viewer.username}/movie'
        self.key = profile_list_read_model.movie_key(self.user_id)
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def read(self, section, **params):
        response = await self.client.get(f'{self.root}/{section}', params=params)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        return response.json()

    async def document(self, *, current=True):
        async with self.Session() as db:
            return await read_models.read_document(db, self.key, allow_stale=not current)

    async def test_cold_and_warm_windows_keep_visibility_and_notes_current(self):
        async with self.Session.begin() as db:
            anime = Media(title='A film', media_type=MediaType.movie,
                tmdb_data={'genres': ['Animation'], 'origin_country': ['JP']})
            db.add(anime)
            await db.flush()
            entry = await db.scalar(select(TrackedEntry).where(TrackedEntry.user_id == self.user_id))
            entry.notes = 'Live list note'
            db.add_all([TrackedEntry(user_id=self.user_id, media_id=anime.id, status='completed'),
                        MediaFavorite(user_id=self.user_id, media_id=self.media_id)])
            anime_id = anime.id

        cold = await self.read('list', offset=1, limit=1)
        self.assertEqual(len(cold['results']), 1)
        self.assertEqual(cold['results'][0]['entry']['notes'], 'Live list note')
        self.assertTrue(cold['results'][0]['entry']['favorite'])
        await self.read('index')
        initial = await self.document()
        self.assertEqual(initial.revision, 1)
        self.assertNotIn('Live list note', str(initial.payload))
        with patch.object(screen_list, 'members', side_effect=AssertionError('Warm membership loaded live')):
            self.assertEqual(await self.read('list', offset=1, limit=1), cold)
            index = await self.read('index')
            self.assertEqual([row[0] for row in index['results']], [anime_id, self.media_id])
            async with self.Session.begin() as db:
                await db.execute(update(GlobalSettings).values(show_anime=False))
            index = await self.read('index')
            self.assertEqual([(row[0], row[-1]) for row in index['results']], [(self.media_id, 0)])
            self.viewer = None
            visitor = await self.read('list', favorites='true')
            self.assertEqual([row['id'] for row in visitor['results']], [self.media_id])
            self.assertNotIn('entry', visitor['results'][0])
        self.assertEqual(await self.document(), initial)

        async with self.Session.begin() as db:
            await db.execute(update(UserProfileData).values(privacy_level=PrivacyLevel.private))
        blocked = await self.client.get(f'{self.root}/list')
        self.assertEqual(blocked.status_code, 403)
        self.assertNotIn('Live list note', blocked.text)

    async def test_movie_window_is_one_statement_with_current_library_and_public_notes(self):
        from sqlalchemy import event
        from models import MediaServerConnection
        from models.streaming_library import StreamingLibraryIntent

        async with self.Session.begin() as db:
            db.add(MediaServerConnection(user_id=self.user_id, name='test', type='stremio', url='https://example.test', token='fixture'))
            db.add(StreamingLibraryIntent(user_id=self.user_id, media_id=self.media_id, desired=True))
            movie = await db.get(Media, self.media_id)
            movie.tagline = None
            movie.tmdb_data = {'tagline': 'Metadata tagline', 'genres': [{'name': 'Drama'}], '_anylist_artwork_preview':
                               {'image': 'https://artworks.thetvdb.com/fixture.jpg'}}
            tracked = await db.scalar(select(TrackedEntry).where(TrackedEntry.media_id == movie.id))
            tracked.notes = 'Visible with this list'
        for viewer in (self.viewer, None):
            self.viewer = viewer
            for params in ({'genre':'Drama'}, {'sort':'progress'}, {'q':'%'}, {'offset':100}):
                with patch.object(profile_list_read_model, 'enabled', return_value=False):
                    expected = await self.read('list', **params)
                calls = []
                def capture(conn, cursor, statement, parameters, context, many):
                    calls.append(statement)
                event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
                try:
                    actual = await self.read('list', **params)
                finally:
                    event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
                self.assertEqual(actual, expected)
                self.assertEqual(len(calls), 1)
                for card in actual['results']:
                    self.assertEqual(card['tagline'], 'Metadata tagline')
                    self.assertEqual(card['notes'], 'Visible with this list')
                    if viewer:
                        self.assertEqual(card['editor_library'], {'available': True, 'desired': True})
                    else:
                        self.assertNotIn('editor_library', card)

    async def test_movie_local_filter_seed_requires_complete_authorized_title_window(self):
        async with self.Session.begin() as db:
            movie = Media(title='Film: 100% Match', media_type=MediaType.movie, release_date='2024-01-02',
                          tmdb_data={'genres': [{'name': 'Drama'}]})
            db.add(movie)
            await db.flush()
            movie_id = movie.id
            db.add(TrackedEntry(user_id=self.user_id, media_id=movie_id, status='planning', favorite=True))
        page = await self.read('list', include_local_filters='true', limit=20)
        snapshot = page.pop('local_filter_index')
        self.assertTrue(snapshot['complete'])
        self.assertTrue(snapshot['title_filters_only'])
        self.assertEqual({row[0] for row in snapshot['results']}, {row['id'] for row in page['results']})
        self.assertEqual(next(row[:9] for row in snapshot['results'] if row[0] == movie_id),
                         [movie_id, 'film: 100% match', 'planning', None, None, None, '2024', ['Drama'], True])
        self.assertEqual(page, await self.read('list', limit=20))
        for filters in ({'limit': 1}, {'offset': 1}, {'q': '%'}, {'status': 'planning'},
                        {'genre': 'Drama'}, {'year': '2024'}, {'favorites': 'true'}, {'sort': 'score'}):
            with self.subTest(filters=filters):
                result = await self.read('list', include_local_filters='true', **filters)
                self.assertNotIn('local_filter_index', result)
        async with self.Session.begin() as db:
            await db.execute(update(UserProfileData).where(UserProfileData.user_id == self.user_id)
                             .values(privacy_level=PrivacyLevel.private))
        self.viewer = None
        denied = await self.client.get(f'{self.root}/list', params={'include_local_filters': 'true'})
        self.assertIn(denied.status_code, (401, 403))
        self.assertNotIn('local_filter_index', denied.text)

    async def test_screen_resident_seed_reuses_authorized_rows_in_one_statement(self):
        from sqlalchemy import event
        from core import indexed_profile_placements as indexed, screen_list_resident as resident

        async with self.Session.begin() as db:
            for kind in (MediaType.movie, MediaType.series):
                titles = [Media(title=f'{kind.value} {name}', media_type=kind, release_date='2024-01-02',
                                tmdb_data={'genres': [{'name': 'Drama'}]}) for name in ('Alpha', 'Beta')]
                db.add_all(titles)
                await db.flush()
                db.add_all([TrackedEntry(user_id=self.user_id, media_id=title.id, status='completed',
                                         rating_mode='average', season_scores={'1': score}, favorite=True, notes='Visible')
                            for title, score in zip(titles, (6, 9))])
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id), 2)

        async def route(scope, **params):
            response = await self.client.get(f'{self.root.rsplit("/", 1)[0]}/{scope}/list', params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        calls = []

        def capture(conn, cursor, statement, parameters, context, many):
            calls.append(statement)

        def row_id(row):
            return row.get('list_id', row['id'])

        owner = self.viewer
        with patch.object(profile_list_read_model, 'indexed_enabled', return_value=True):
            for scope in ('movie', 'series', 'all'):
                for viewer in (owner, None):
                    self.viewer = viewer
                    with self.subTest(scope=scope, owner=bool(viewer)):
                        expected = await route(scope, sort='score', limit=1)
                        complete = await route(scope, sort='score')
                        title_order = await route(scope, sort='title', status='completed', year='2024')
                        calls.clear()
                        event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
                        try:
                            page = await route(scope, sort='score', limit=1, include_resident_list='true')
                        finally:
                            event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
                        self.assertEqual(len(calls), 1)
                        tail = page.pop('resident_rows')
                        snapshot = page.pop('local_filter_index')
                        self.assertTrue(snapshot['complete'])
                        self.assertEqual(page, expected)
                        self.assertEqual(page['results'] + tail, complete['results'])
                        self.assertEqual({row[0] for row in snapshot['results']}, {row_id(row) for row in complete['results']})
                        self.assertEqual([row[0] for row in snapshot['results'] if row[6] == '2024'],
                                         [row_id(row) for row in title_order['results']])
                        scores = [6, 6, 9, 9] if scope == 'all' else [6, 9]
                        self.assertEqual(sorted(row[3] for row in snapshot['results'] if row[6] == '2024'), scores)
                        title_seed = await route(scope, sort='title', limit=1, include_resident_list='true')
                        self.assertEqual(title_seed['local_filter_index'], snapshot)
                        for cap in ('RESIDENT_LIMIT', 'RESIDENT_BYTES'):
                            with patch.object(resident, cap, 1):
                                self.assertEqual(await route(scope, sort='score', limit=1, include_resident_list='true'),
                                                 expected)
                        self.assertEqual(await route(scope, year='2024', include_resident_list='true'),
                                         await route(scope, year='2024'))

    async def test_movie_window_uses_backfilled_facts_and_refreshes_only_changes(self):
        baseline = await self.read('list')
        self.assertIn(self.media_id, {row['id'] for row in baseline['results']})
        fact = text('SELECT xmin::text FROM movie_list_facts WHERE id=:id')
        async with self.Session.begin() as db:
            revision = await db.scalar(fact, {'id': self.media_id})
            self.assertIsNotNone(revision)
            movie = await db.get(Media, self.media_id)
            movie.tmdb_data = {**(movie.tmdb_data or {}), 'overview': 'Changed description'}
        async with self.Session.begin() as db:
            self.assertEqual(await db.scalar(fact, {'id': self.media_id}), revision)
            movie = await db.get(Media, self.media_id)
            movie.title = 'Revised movie'
            movie.release_date = '2025-01-02'
            movie.tmdb_data = {'genres': ['Drama', {'name': 'Adventure'}]}
        new_window = await self.read('list', q='revised', year='2025', genre='Adventure')
        self.assertEqual([row['id'] for row in new_window['results']], [self.media_id])
        self.assertIn('Adventure', new_window['genres'])
        self.assertIn('2025', new_window['years'])
        async with self.Session.begin() as db:
            movie = await db.get(Media, self.media_id)
            movie.tmdb_data = {'genres': [{'name': 'Animation'}], 'production_countries': [{'iso_3166_1': 'jp'}]}
            await db.execute(update(GlobalSettings).values(show_anime=False))
        self.assertNotIn(self.media_id, {row['id'] for row in (await self.read('list'))['results']})
        async with self.Session.begin() as db:
            await db.execute(update(GlobalSettings).values(show_anime=True))
        self.assertIn(self.media_id, {row['id'] for row in (await self.read('list'))['results']})
        async with self.Session.begin() as db:
            await db.execute(update(Media).where(Media.id == self.media_id).values(media_type=MediaType.series))
        self.assertNotIn(self.media_id, {row['id'] for row in (await self.read('list'))['results']})

    async def test_combined_window_uses_current_owner_library_intent_over_observation(self):
        from models import Collection, CollectionFile, MediaServerConnection
        from models.base import CollectionSource
        from models.streaming_library import StreamingLibraryIntent

        async with self.Session.begin() as db:
            connection = MediaServerConnection(user_id=self.user_id, type='stremio', name='Library',
                                               url='https://example.test', token='fixture')
            collection = Collection(user_id=self.user_id, media_id=self.media_id)
            db.add_all([connection, collection])
            await db.flush()
            db.add(CollectionFile(collection_id=collection.id, connection_id=connection.id, source=CollectionSource.stremio))
        url = f'{self.root.rsplit("/", 1)[0]}/all/list'

        async def card():
            response = await self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()['results'][0]

        self.assertEqual((await card())['editor_library'], {'available': True, 'desired': True})
        async with self.Session.begin() as db:
            db.add(StreamingLibraryIntent(user_id=self.user_id, media_id=self.media_id, desired=False))
        self.assertEqual((await card())['editor_library'], {'available': True, 'desired': False})
        self.viewer = None
        self.assertNotIn('editor_library', await card())

    async def test_authoritative_changes_invalidate_whole_membership_on_commit(self):
        before = await self.read('index')
        self.assertEqual(before['results'][0][2:5], ['completed', 8, 1])
        change = await self.client.patch(f'/tracking/entry/{self.media_id}', json={'favorite': True})
        self.assertEqual(change.status_code, 200, change.text)
        self.assertIsNone(await self.document())
        before = await self.read('index')
        self.assertTrue(before['results'][0][8])
        async with self.Session() as db:
            await db.execute(update(TrackedEntry).values(status='planning', manual_score=3, progress=0))
            await db.execute(delete(WatchEvent))
            await db.rollback()
        self.assertEqual(await self.read('index'), before)
        self.assertEqual((await self.document()).revision, 2)

        async with self.Session.begin() as db:
            await db.execute(update(TrackedEntry).values(status='planning', manual_score=3, progress=0))
            await db.execute(delete(WatchEvent))
        self.assertIsNone(await self.document())
        self.assertTrue((await self.document(current=False)).stale)
        self.assertEqual((await self.read('index'))['results'][0][2:5], ['planning', 3, 0])
        self.assertEqual((await self.document()).revision, 3)

        async with self.Session.begin() as db:
            db.add(WatchEvent(user_id=self.user_id, media_id=self.media_id, completed=True))
        self.assertIsNone(await self.document())
        self.assertEqual((await self.read('index'))['results'][0][4], 1)

        async with self.Session.begin() as db:
            await db.execute(update(Media).where(Media.id == self.media_id).values(title='Changed film'))
        self.assertIsNone(await self.document())
        self.assertEqual((await self.read('index'))['results'][0][1], 'changed film')

    async def test_oversized_membership_keeps_windows_and_recovers_after_a_title_is_removed(self):
        async with self.Session.begin() as db:
            movie = Media(title='Another film', media_type=MediaType.movie)
            db.add(movie)
            await db.flush()
            db.add(TrackedEntry(user_id=self.user_id, media_id=movie.id, status='completed'))
            extra_id = movie.id

        with patch.object(profile_list_read_model, 'MAX_PREPARED_MEMBERS', 1):
            first = await self.read('list', limit=1)
            second = await self.read('list', offset=1, limit=1)
            self.assertEqual(first['total'], 2)
            self.assertEqual([row['id'] for row in first['results'] + second['results']], [extra_id, self.media_id])
            await self.read('index')
            self.assertIsNone((await self.document()).payload['members'])
            async with self.Session.begin() as db:
                await db.execute(delete(Media).where(Media.id == extra_id))
            self.assertIsNone(await self.document())
            index = await self.read('index')
            self.assertEqual([row[0] for row in index['results']], [self.media_id])
            self.assertIsNotNone((await self.document()).payload['members'])

    async def test_independent_favorite_serializes_with_the_first_tracked_row(self):
        async with self.Session.begin() as db:
            film = Media(title='Concurrent film', media_type=MediaType.movie)
            db.add(film)
            await db.flush()
            film_id = film.id

        async with self.Session() as favorite, self.Session() as tracking:
            favorite.add(MediaFavorite(user_id=self.user_id, media_id=film_id))
            await favorite.flush()
            tracking.add(TrackedEntry(user_id=self.user_id, media_id=film_id, status='planning'))
            commit = asyncio.create_task(tracking.commit())
            try:
                done, _ = await asyncio.wait({commit}, timeout=.1)
                self.assertFalse(done, 'Tracking must share the revision fence before the favorite commits')
            finally:
                await favorite.commit()
                await asyncio.wait_for(commit, timeout=3)

        index = await self.read('index')
        row = next(row for row in index['results'] if row[0] == film_id)
        self.assertTrue(row[8])
        self.assertEqual(await self.read('index'), index)

    async def test_series_and_combined_documents_reuse_inputs_with_current_release_progress(self):
        async with self.Session.begin() as db:
            series = Media(title='A series', media_type=MediaType.series,
                tmdb_data={'tracking_catalogue_refreshed_at': '2026-01-01', 'tracking_episode_ids': [5050]})
            episode = Media(title='Episode one', media_type=MediaType.episode, tmdb_id=5050, season_number=1,
                episode_number=1, release_date='2099-01-01')
            db.add_all([series, episode])
            await db.flush()
            db.add_all([TrackedEntry(user_id=self.user_id, media_id=series.id, status='completed'),
                        WatchEvent(user_id=self.user_id, media_id=episode.id, completed=True)])
            series_id, episode_id = series.id, episode.id

        async def index(scope):
            url = f'{self.root.rsplit("/", 1)[0]}/{scope}/index'
            response = await self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text)
            return {row[0]: row for row in response.json()['results']}

        self.assertEqual((await index('series'))[series_id][4], 0)
        self.assertEqual((await index('all'))[series_id][4], 0)
        async with self.Session.begin() as db:
            # Episode release eligibility must still come from current evidence.
            await db.execute(update(Media).where(Media.id == episode_id).values(release_date='2020-01-01'))
        with patch.object(screen_list, 'member_inputs', side_effect=AssertionError('Warm membership loaded live')):
            self.assertEqual((await index('series'))[series_id][4], 1)
            self.assertEqual((await index('all'))[series_id][4], 1)
        async with self.Session.begin() as db:
            await db.execute(update(TrackedEntry).where(TrackedEntry.media_id == series_id).values(manual_score=9))
        self.assertEqual((await index('series'))[series_id][3], 9)
        self.assertEqual((await index('all'))[series_id][3], 9)

    async def test_compact_series_facts_preserve_legacy_release_boundary_and_reconciled_order(self):
        from datetime import date, datetime, timezone
        from models.seasons import SeasonTracking, SeriesSeason

        day = date(2026, 12, 2)
        async with self.Session.begin() as db:
            legacy = Media(title='Legacy series', media_type=MediaType.series,
                tvdb_air_schedule={'time': '16:00', 'zone': 'UTC'},
                tmdb_data={'seasons': [{'season_number': 1, 'episode_count': 3, 'name': 'First'}],
                           'tracking_catalogue_provider': 'tvdb', 'tracking_episode_ids': [601, 602, 603],
                           'tracking_catalogue_refreshed_at': '2026-01-01'})
            reconciled = Media(title='Reconciled series', media_type=MediaType.series)
            released = Media(title='Earlier episode', media_type=MediaType.episode, tvdb_id=601,
                             season_number=1, episode_number=1, release_date='2026-12-01')
            due = Media(title='Timed episode', media_type=MediaType.episode, tvdb_id=602,
                        season_number=1, episode_number=2, release_date=day.isoformat())
            unknown = Media(title='Unknown release', media_type=MediaType.episode, tvdb_id=603,
                            season_number=1, episode_number=3, release_date='')
            db.add_all([legacy, reconciled, released, due, unknown])
            await db.flush()
            # The imported ID overlaps with the TVDB evidence and must count once.
            legacy.tmdb_data = {**legacy.tmdb_data, 'tracking_import_episode_media_ids': [released.id]}
            season = SeriesSeason(media_id=reconciled.id, episode_order='tvdb:dvd', season_number=3,
                                  membership_key='fixture-order', episode_ids=[released.id, due.id],
                                  metadata_payload={'name': 'Alternate order'})
            db.add_all([season, TrackedEntry(user_id=self.user_id, media_id=legacy.id, status='watching', progress=1),
                        TrackedEntry(user_id=self.user_id, media_id=reconciled.id, status='watching', progress=1),
                        WatchEvent(user_id=self.user_id, media_id=released.id, completed=True),
                        WatchEvent(user_id=self.user_id, media_id=due.id, completed=True),
                        WatchEvent(user_id=self.user_id, media_id=unknown.id, completed=True)])
            await db.flush()
            db.add(SeasonTracking(user_id=self.user_id, season_id=season.id, watched_episodes=1))
            old_id, dvd_id, unknown_id = legacy.id, reconciled.id, unknown.id

        season_id = screen_list.season_row_id
        for hour, imported in ((15, False), (17, False), (17, True)):
            if imported:
                async with self.Session.begin() as db:
                    (await db.get(Media, unknown_id)).tmdb_data = {'tracking_import_released': True}
            instant = datetime(2026, 12, 2, hour, tzinfo=timezone.utc)
            with patch.object(screen_list, 'date', wraps=date) as clock_day, patch.object(
                    screen_list, 'datetime', wraps=datetime) as clock_time:
                clock_day.today.return_value = day
                clock_time.now.return_value = instant
                for scope in ('series', 'all'):
                    root = self.root.rsplit('/', 1)[0]
                    response = await self.client.get(f'{root}/{scope}/index')
                    self.assertEqual(response.status_code, 200, response.text)
                    index = response.json()
                    rows = {r[0]: r for r in index['results']}
                    canonical = {r[0]: r[1:] for r in index['canonical_membership']['rows']}
                    self.assertEqual(canonical[old_id], ['series', 'watching', None])
                    self.assertEqual(canonical[dvd_id], ['series', 'watching', None])
                    self.assertNotIn(season_id(dvd_id, 3), canonical)
                    self.assertEqual(rows[season_id(dvd_id, 3)][2:5], ['watching', None, 1])
                    if not imported:
                        self.assertEqual(rows[season_id(old_id, 1)][2:5],
                                         ['watching', None, 1 if hour < 16 else 2])
                    else:
                        self.assertNotIn(season_id(old_id, 1), rows)
                        self.assertEqual(rows[old_id][2:5], ['completed', None, 3])

    async def test_indexed_placements_rebuild_only_stale_titles_at_release_or_after_edit(self):
        from datetime import datetime, timezone

        from core import indexed_profile_placements as indexed

        before = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
        async with self.Session.begin() as db:
            series = Media(title='A series', media_type=MediaType.series,
                tvdb_air_schedule={'time': '16:00', 'zone':'UTC'},
                tmdb_data={'seasons': [{'season_number': 1, 'episode_count': 1, 'name': 'First'}],
                           'tracking_catalogue_provider': 'tvdb', 'tracking_episode_ids': [601],
                           'tracking_catalogue_refreshed_at': '2026-01-01'})
            episode = Media(title='Timed episode', media_type=MediaType.episode, tvdb_id=601,
                            season_number=1, episode_number=1, release_date='2026-12-02')
            db.add_all([series, episode])
            await db.flush()
            db.add_all([TrackedEntry(user_id=self.user_id, media_id=series.id, status='watching', progress=1,
                                     notes='Stay out of the placement'),
                        WatchEvent(user_id=self.user_id, media_id=episode.id, completed=True)])
            series_id, episode_id = series.id, episode.id

        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id, now=before), 1)
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id, now=before), 0)

        async def series_rows():
            async with self.Session() as db:
                rows = (await db.execute(text("""SELECT row_id, status, progress FROM screen_profile_placement_rows
                    WHERE user_id=:owner AND media_id=:media"""), dict(owner=self.user_id, media=series_id))).all()
                return [tuple(row) for row in rows]

        self.assertEqual(await series_rows(), [(screen_list.season_row_id(series_id, 1), 'watching', 0)])
        after = before.replace(hour=17)
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id, now=after), 1)
        self.assertEqual(await series_rows(), [(series_id, 'completed', 1)])
        async with self.Session.begin() as db:
            await db.execute(update(WatchEvent).where(WatchEvent.media_id == episode_id).values(completed=False))
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id, now=after), 1)
        self.assertEqual(await series_rows(), [(screen_list.season_row_id(series_id, 1), 'watching', 0)])
        async with self.Session.begin() as db:
            await db.execute(delete(TrackedEntry).where(TrackedEntry.media_id == series_id))
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id, now=after), 0)
        self.assertEqual(await series_rows(), [])

    async def test_indexed_window_matches_live_and_admits_republication_after_committed_edits(self):
        from core import indexed_profile_placements as indexed

        async with self.Session.begin() as db:
            titles = [Media(title=label, media_type=MediaType.series) for label in ('Beta', 'Alpha')]
            db.add_all(titles)
            await db.flush()
            ids = [title.id for title in titles]
            db.add_all([TrackedEntry(user_id=self.user_id, media_id=identifier, status='watching') for identifier in ids])

        async def route(scope, **params):
            response = await self.client.get(f'{self.root.rsplit("/", 1)[0]}/{scope}/list', params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        for scope in ('series', 'all'):
            for sort in ('title', 'score', 'progress', 'updated'):
                params = dict(sort=sort, limit=1, offset=1)
                expected = await route(scope, **params)
                with patch.object(profile_list_read_model, 'indexed_enabled', return_value=True):
                    self.assertEqual(await route(scope, **params), expected)
                    with patch.object(indexed, 'refresh_requested_owner', side_effect=AssertionError('already current')):
                        self.assertEqual(await route(scope, **params), expected)

        async with self.Session.begin() as db:
            await db.execute(update(TrackedEntry).where(TrackedEntry.media_id.in_(ids)).values(status='dropped'))
        with patch.object(profile_list_read_model, 'indexed_enabled', return_value=True):
            self.assertEqual((await route('all', status='dropped'))['total'], 2)
            with patch.object(indexed, 'refresh_requested_owner', side_effect=AssertionError('already republished')):
                self.assertEqual((await route('all', status='dropped'))['total'], 2)

        async with self.Session.begin() as db:
            await db.execute(update(UserProfileData).where(UserProfileData.user_id == self.user_id)
                             .values(privacy_level=PrivacyLevel.private))
        self.viewer = None
        with patch.object(profile_list_read_model, 'indexed_enabled', return_value=True), patch.object(
                indexed, 'refresh_requested_owner', side_effect=AssertionError('private request admitted work')):
            response = await self.client.get(f'{self.root.rsplit("/", 1)[0]}/all/list')
        self.assertEqual(response.status_code, 403)

    async def test_combined_preference_and_movie_edits_reuse_only_series_placements(self):
        from core import indexed_profile_placements as indexed

        async with self.Session.begin() as db:
            series = Media(title='Shared series', media_type=MediaType.series)
            db.add(series)
            await db.flush()
            series_id = series.id
            db.add(TrackedEntry(user_id=self.user_id, media_id=series_id, status='planning'))
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id), 1)

        async def placements():
            async with self.Session() as db:
                return (await db.execute(text('SELECT media_id, xmin::text FROM screen_profile_placements'))).all()

        initial = await placements()
        self.assertEqual([row.media_id for row in initial], [series_id])
        root = self.root.rsplit('/', 1)[0]
        with patch.object(profile_list_read_model, 'indexed_enabled', return_value=True), patch.object(
                indexed, 'refresh_requested_owner', side_effect=AssertionError('The series placement is current')):
            for combined in (True, False, True):
                preference = await self.client.patch('/tracking/preferences', json={'combine_lists': combined})
                self.assertEqual(preference.status_code, 200, preference.text)
                scope = 'all' if combined else 'series'
                response = await self.client.get(f'{root}/{scope}/list')
                self.assertEqual(response.status_code, 200, response.text)
                payload = response.json()
                self.assertIs(payload['profile']['combine_lists'], combined)
                expected = {series_id, self.media_id} if combined else {series_id}
                self.assertEqual({row['id'] for row in payload['results']}, expected)
            async with self.Session.begin() as db:
                await db.execute(update(TrackedEntry).where(TrackedEntry.media_id == self.media_id)
                                 .values(status='dropped', rating_mode='average', season_scores={'2147483648': 8}))
                db.add(WatchEvent(user_id=self.user_id, media_id=self.media_id, completed=True))
            response = await self.client.get(f'{root}/all/list', params={'status': 'dropped', 'sort': 'progress'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([(row['id'], row['progress']) for row in response.json()['results']], [(self.media_id, 1)])
            scored = await self.client.get(f'{root}/all/list', params={'status': 'dropped', 'sort': 'score'})
            self.assertEqual(scored.status_code, 200, scored.text)
            self.assertEqual([(row['id'], row['score']) for row in scored.json()['results']], [(self.media_id, 8)])
        self.assertEqual(await placements(), initial)

    async def test_indexed_publisher_rejects_a_snapshot_changed_by_a_concurrent_commit(self):
        from sqlalchemy.exc import DBAPIError

        from core import indexed_profile_placements as indexed

        async with self.Session.begin() as db:
            series = Media(title='Fenced series', media_type=MediaType.series)
            db.add(series)
            await db.flush()
            series_id = series.id
            db.add(TrackedEntry(user_id=self.user_id, media_id=series_id, status='planning'))
        # Register an existing fence so this exercises the ordinary re-publish race.
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id), 1)
        original_lock = read_models.lock_sources

        async def edit_before_lock(db, observed):
            async with self.Session.begin() as writer:
                await writer.execute(update(TrackedEntry).where(TrackedEntry.media_id == series_id)
                                     .values(status='dropped'))
            return await original_lock(db, observed)

        with patch.object(read_models, 'lock_sources', side_effect=edit_before_lock):
            with self.assertRaises(DBAPIError) as raised:
                async with self.Session.begin() as db:
                    await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
                    await indexed.publish_titles(db, self.user_id, [series_id])
        self.assertEqual(raised.exception.orig.sqlstate, '40001')
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id), 1)
        async with self.Session() as db:
            status = await db.scalar(text('SELECT status FROM screen_profile_placement_rows WHERE user_id = :owner'),
                                     dict(owner=self.user_id))
        self.assertEqual(status, 'dropped')

    async def test_indexed_window_reads_alternate_season_and_editor_overlay_in_one_statement(self):
        from sqlalchemy import event

        from core import indexed_profile_placements as indexed
        from models import MediaServerConnection, Show, ShowEpisodePosition
        from models.seasons import SeasonTracking, SeriesSeason
        from models.streaming_library import StreamingLibraryIntent

        async with self.Session.begin() as db:
            show = Show(title='Indexed alternate', tmdb_id=9121)
            series = Media(title=show.title, media_type=MediaType.series, tmdb_id=show.tmdb_id,
                tmdb_data={'tracking_episode_ids': [912101, 912102], 'tracking_catalogue_refreshed_at':'2025-01-01'})
            db.add_all([show, series])
            await db.flush()
            episodes = [Media(title=f'Episode {n}', media_type=MediaType.episode, show_id=show.id,
                tmdb_id=912100+n, season_number=1, episode_number=n, release_date='2020-01-01') for n in (1, 2)]
            season = SeriesSeason(media_id=series.id, episode_order='tvdb:dvd', season_number=3,
                membership_key='alternate', episode_ids=[912101, 912102], metadata_payload={'name':'Alternate'})
            db.add_all([*episodes, season, TrackedEntry(user_id=self.user_id, media_id=series.id, status='watching', progress=1),
                MediaServerConnection(user_id=self.user_id, type='stremio', name='Library',
                                      url='https://example.test', token='fixture'),
                StreamingLibraryIntent(user_id=self.user_id, media_id=series.id, desired=True)])
            for n in (1, 2):
                db.add(ShowEpisodePosition(series_tmdb_id=show.tmdb_id, order_key='tvdb:dvd', display_season=3,
                    display_episode=n, tmdb_episode_id=912100+n, tmdb_season_number=1, tmdb_episode_number=n))
            await db.flush()
            db.add(WatchEvent(user_id=self.user_id, media_id=episodes[0].id, completed=True))
            db.add(SeasonTracking(user_id=self.user_id, season_id=season.id, watched_episodes=1))
            series_id = series.id
        self.assertEqual(await indexed.refresh_batch(self.engine, self.user_id), 1)
        url = f'{self.root.rsplit("/", 1)[0]}/all/list'
        for viewer in (self.viewer, None):
            self.viewer = viewer
            params = {'status':'watching','limit':1}
            expected = (await self.client.get(url, params=params)).json()
            calls = []
            def capture(conn, cursor, statement, parameters, context, many):
                calls.append(statement)
            event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
            try:
                with patch.object(profile_list_read_model, 'indexed_enabled', return_value=True):
                    response = await self.client.get(url, params=params)
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), expected)
            self.assertEqual(len(calls), 1)
            card = response.json()['results'][0]
            self.assertEqual(card['list_id'], screen_list.season_row_id(series_id, 3))
            self.assertEqual(card['list_season']['order'], 'tvdb:dvd')
            if viewer:
                self.assertEqual(card['editor_library'], {'available':True, 'desired':True})
            else:
                self.assertNotIn('editor_library', card)

        async with self.Session.begin() as db:
            await db.execute(update(Media).where(Media.id == self.media_id).values(title='A Movie'))
            await db.execute(update(TrackedEntry).where(TrackedEntry.media_id == self.media_id).values(status='watching'))
        with patch.object(profile_list_read_model, 'indexed_enabled', return_value=True):
            ordinary = (await self.client.get(url, params={'limit': 1})).json()
            fallback = (await self.client.get(url, params={'limit': 1, 'include_resident_list': True})).json()
            self.assertEqual(ordinary['results'][0]['id'], self.media_id)
            self.assertEqual(fallback, ordinary)
            resident = (await self.client.get(url, params={'limit': 2, 'include_resident_list': True})).json()
            self.assertTrue(resident['local_filter_index']['complete'])
            self.assertEqual(resident['resident_rows'], [])

    async def test_game_windows_match_live_and_unlisted_children_disappear(self):
        self.app.include_router(games_router)
        self.app.dependency_overrides[approved_games_viewer] = lambda: self.viewer
        async with self.Session.begin() as db:
            base, child, retained = [CatalogueEntity(name=name, kind='game', attributes={
                'release_date': '2024-01-01', 'genres': ['Adventure']}) for name in ('Z Base', 'A Expansion', 'Retained')]
            db.add_all([base, child, retained])
            await db.flush()
            entry = GameEntry(user_id=self.user_id, work_id=base.id, status='playing', notes='Game editor note',
                              total_seconds=100, score=7)
            db.add(entry)
            await db.flush()
            db.add_all([GameChildState(user_id=self.user_id, work_id=child.id, base_work_id=base.id,
                                      base_entry_id=entry.id, status='planning', score=9),
                        GameChildState(user_id=self.user_id, work_id=retained.id, base_work_id=base.id),
                        GameFavorite(user_id=self.user_id, work_id=child.id)])
            child_id = child.id

        root = f'/tracking/games/users/{self.viewer.username}'
        queries = [{'sort': sort, 'grouped': grouped, 'limit': 1, 'offset': 1} for sort in (
            'title', 'score', 'progress', 'updated') for grouped in ('true', 'false')]
        queries.append({'complete': 'true', 'genre': 'Adventure', 'year': 2024, 'favorites': 'true'})

        async def window(**params):
            response = await self.client.get(f'{root}/list', params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            return response.json()

        with patch.object(profile_list_read_model, 'enabled', return_value=False):
            expected = [await window(**query) for query in queries]
            expected_index = (await self.client.get(f'{root}/index')).json()
        self.assertEqual(await window(**queries[0]), expected[0])
        self.assertEqual((await self.client.get(f'{root}/index')).json(), expected_index)
        with patch('core.game_profile_list.live_page', side_effect=AssertionError('Warm game selection loaded live')):
            self.assertEqual([await window(**query) for query in queries], expected)
            self.assertEqual((await self.client.get(f'{root}/index')).json(), expected_index)
            self.assertFalse((await self.client.get(f'{root}/index', params={'limit': 1})).json()['complete'])
        key = profile_list_read_model.screen_key(self.user_id, 'game', False)
        async with self.Session.begin() as db:
            document = await read_models.read_document(db, key, allow_stale=False)
            self.assertNotIn('Game editor note', str(document.payload))
            await db.execute(update(GameChildState).where(GameChildState.work_id == child_id).values(base_entry_id=None))
        self.assertEqual((await window())['total'], 1)
        self.assertEqual((await window(favorites='true'))['total'], 0)

    async def test_game_document_byte_limit_keeps_the_normal_live_window(self):
        self.app.include_router(games_router)
        self.app.dependency_overrides[approved_games_viewer] = lambda: self.viewer
        async with self.Session.begin() as db:
            game = CatalogueEntity(name='G' * 500, kind='game', attributes={})
            db.add(game)
            await db.flush()
            db.add(GameEntry(user_id=self.user_id, work_id=game.id))

        url = f'/tracking/games/users/{self.viewer.username}/list'
        key = profile_list_read_model.screen_key(self.user_id, 'game', False)
        with patch.object(profile_list_read_model, 'MAX_PREPARED_BYTES', 300):
            first = await self.client.get(url)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()['total'], 1)
            index_url = url.rsplit('/', 1)[0] + '/index'
            self.assertEqual((await self.client.get(index_url)).status_code, 200)
            async with self.Session.begin() as db:
                document = await read_models.read_document(db, key, allow_stale=False)
                self.assertEqual(document.payload, {'rows': None})
                await db.execute(update(CatalogueEntity).where(CatalogueEntity.kind == 'game').values(name='Short game'))
            refreshed = await self.client.get(url)
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertEqual(refreshed.json()['total'], 1)
            self.assertEqual((await self.client.get(index_url)).status_code, 200)
            async with self.Session() as db:
                document = await read_models.read_document(db, key, allow_stale=False)
                self.assertEqual(document.payload['rows'][0][1], 'short game')
