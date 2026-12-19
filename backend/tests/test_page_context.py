"""Real private page reads against the explicit disposable tracking database."""
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import event, literal_column, select

import test_tracking_api as fixture
from core.security import create_access_token, create_session_token
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user, get_optional_user_or_api_key
from models import GlobalSettings, Media, MediaServerConnection, Show, UserSettings, WatchEvent
from models.base import CollectionSource, MediaType
from models.netflix_import import NetflixImportSession
from models.sync import SyncJob, SyncStatus
from models.tracking import MediaFavorite, SyncReview, TrackedEntry, TrackingPreferences
from routers.auth import router as auth_router


@unittest.skipUnless(os.getenv('TRACKING_TEST_DATABASE_URL'), 'Requires disposable PostgreSQL')
class PageContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.TrackingApiTests.asyncSetUp(self)
        app = self.client._transport.app
        app.include_router(auth_router, prefix='/auth')
        for dependency in (get_current_user, get_current_user_or_api_key, get_optional_user, get_optional_user_or_api_key):
            app.dependency_overrides.pop(dependency, None)
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.owner)
        self.db.add(UserSettings(user_id=self.owner.id, blur_explicit=False,
            preferences={'include_rereleases': True}, trakt_access_token='private-provider-token'))
        self.db.add(TrackingPreferences(user_id=self.owner.id, combine_lists=False))
        await self.db.commit()
        self.statements = []
        def observe(conn, cursor, statement, params, context, executemany):
            self.statements.append(statement)
        self.observe = observe
        event.listen(self.engine.sync_engine, 'before_cursor_execute', observe)

    async def asyncTearDown(self):
        event.remove(self.engine.sync_engine, 'before_cursor_execute', self.observe)
        await fixture.TrackingApiTests.asyncTearDown(self)

    async def get(self, path):
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_home_progress_matches_legacy_watching_rows_and_current_owner(self):
        episodes = [Media(media_type=MediaType.episode, title=f'Episode {n}', tmdb_id=901000+n,
                          season_number=1, episode_number=n, release_date='2020-01-01') for n in (1, 2)]
        anime = Media(media_type=MediaType.movie, title='Anime Film',
                      tmdb_data={'genres': ['aNiMaTiOn'], 'production_countries': [{'iso_3166_1': 'jp'}]})
        self.show.tmdb_data = {'tracking_catalogue_refreshed_at': '2020-01-01',
                               'tracking_episode_ids': [episode.tmdb_id for episode in episodes],
                               'seasons': [{'season_number': 1, 'episode_count': 2, 'name': 'First Season'}]}
        self.db.add_all([*episodes, anime])
        await self.db.flush()
        watching = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='watching', notes='Private note')
        self.db.add_all([watching, TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='watching'),
                         TrackedEntry(user_id=self.owner.id, media_id=anime.id, status='watching'),
                         MediaFavorite(user_id=self.owner.id, media_id=self.show.id),
                         WatchEvent(user_id=self.owner.id, media_id=episodes[0].id, completed=True)])
        settings = await self.db.get(GlobalSettings, 1)
        settings.show_anime = False
        await self.db.commit()

        path = '/tracking/home/progress'
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        actual = response.json()
        legacy = await self.get(f'/tracking/profile/{self.owner.username}/all')
        self.assertEqual(actual, {'entries': [row for row in legacy['entries'] if row['type'] == 'series'],
                                  'watching_count': 2})
        self.assertEqual(actual['entries'][0]['entry']['progress'], 1)
        self.assertEqual(actual['entries'][0]['progress_season']['next_watch_id'], episodes[1].id)
        self.assertTrue(actual['entries'][0]['favorite'])
        self.statements.clear()
        combined = await self.get('/tracking/home/panels?games=false')
        reads = [sql for sql in self.statements if not sql.startswith('SAVEPOINT')]
        self.assertEqual(len(reads), 1, reads)
        self.assertEqual(combined['progress'], actual)
        self.assertEqual(combined['playing'], {'results': [], 'total': 0})

        # A date-only release changes the next episode at the read-time boundary.
        from core.home_panels import read
        episodes[1].release_date = '2020-01-02'
        await self.db.commit()
        claims = (self.owner.id, self.owner.session_version)
        before = await read(self.db, claims, screen=True, games=False, today=date(2020, 1, 1))
        after = await read(self.db, claims, screen=True, games=False, today=date(2020, 1, 2))
        self.assertIsNone(before['progress']['entries'][0]['progress_season']['next_watch_id'])
        self.assertEqual(after['progress']['entries'][0]['progress_season']['next_watch_id'], episodes[1].id)

        settings.show_anime = True
        watching.status = 'completed'
        await self.db.commit()
        self.assertEqual(await self.get(path), {'entries': [], 'watching_count': 2})
        self.assertEqual((await self.get('/tracking/home/panels'))['progress'], {'entries': [], 'watching_count': 2})
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.friend)
        self.assertEqual(await self.get(path), {'entries': [], 'watching_count': 0})
        self.client.headers.pop('Authorization')
        self.assertEqual((await self.client.get(path)).status_code, 401)
        self.assertEqual((await self.client.get('/tracking/home/panels')).status_code, 401)

    async def test_home_upcoming_includes_planned_series_and_uses_show_metadata(self):
        self.show.tmdb_id = 901010
        self.show.tmdb_data = {'seasons': [{'season_number': 2, 'air_date': '2099-01-01'}]}
        show = Show(tmdb_id=self.show.tmdb_id, title=self.show.title, tmdb_data={
            'seasons': [{'season_number': 2, 'air_date': '2099-02-02', 'poster_path': '/season.jpg'}]})
        self.db.add_all([
            TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='planning'),
            show,
        ])
        await self.db.commit()
        result = await self.get('/tracking/upcoming-seasons')
        self.assertEqual([(row['id'], row['release_date'], row['season_poster_path']) for row in result['results']],
                         [(self.show.id, '2099-02-02', '/season.jpg')])
        self.assertEqual((await self.get('/tracking/home/panels'))['upcoming'], result)
        from core.home_panels import read
        later = await read(self.db, (self.owner.id, self.owner.session_version), screen=True, games=False,
                           today=date(2099, 2, 3))
        self.assertEqual(later['upcoming'], {'results': []})
        show.tmdb_data = {'seasons': [{'season_number': 2, 'air_date': '2099-03-01'}]}
        await self.db.commit()
        current = (await self.get('/tracking/home/panels'))['upcoming']['results'][0]
        self.assertEqual(current['release_date'], '2099-03-01')
        self.assertTrue(current['season_artwork_fallback'])
        show.tmdb_data = {'seasons': [{'season_number': 2, 'air_date': '20990302'}]}
        await self.db.commit()
        self.assertEqual((await self.get('/tracking/home/panels'))['upcoming']['results'][0]['release_date'], '2099-03-02')

    async def test_home_panels_games_match_playing_shelf_and_require_current_approval(self):
        from models.catalogue import CatalogueEntity
        from models.games import GameEntry, GameFavorite
        from routers.games import router as games_router

        self.client._transport.app.include_router(games_router)
        games = [CatalogueEntity(kind='game', name=f'Home Game {n}', attributes={'game_class': 'game'})
                 for n in range(13)]
        self.db.add_all(games)
        await self.db.flush()
        self.owner.games_access = True
        entries = [GameEntry(user_id=self.owner.id, work_id=game.id, status='playing', total_seconds=9000)
                   for game in games]
        self.db.add_all(entries)
        self.db.add(GameFavorite(user_id=self.owner.id, work_id=games[0].id))
        await self.db.commit()

        path = '/tracking/home/panels?screen=false'
        self.statements.clear()
        result = await self.client.get(path)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers['cache-control'], 'private, no-store')
        self.assertEqual(len([s for s in self.statements if not s.startswith('SAVEPOINT')]), 1)
        playing = result.json()['playing']
        self.assertEqual(playing, await self.get('/tracking/games/playing?limit=12'))
        self.assertEqual((len(playing['results']), playing['total']), (12, 13))
        self.assertTrue(playing['results'][0]['favorite'])

        entries[0].status = 'completed'
        await self.db.commit()
        result = (await self.get(path))['playing']
        self.assertEqual(result['total'], 12)
        self.assertNotIn(games[0].id, [row['subject']['catalogue_id'] for row in result['results']])

        self.owner.games_access = False
        await self.db.commit()
        self.assertEqual((await self.get(path))['playing'], {'results': [], 'total': 0})
        self.owner.session_version += 1
        await self.db.commit()
        self.assertEqual((await self.client.get(path)).status_code, 401)

    async def test_home_sidebar_uses_current_owner_and_panel_policy_in_one_read(self):
        from models.catalogue import CatalogueEntity
        from models.games import GameEntry

        game = CatalogueEntity(kind='game', name='Sidebar Game', attributes={'game_class': 'game'})
        self.db.add(game)
        await self.db.flush()
        self.db.add_all([GameEntry(user_id=self.owner.id, work_id=game.id, status='playing'),
                         TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='watching')])
        self.owner.games_access = True
        await self.db.commit()

        path = '/tracking/home/panels?sidebar=true'
        legacy = await self.get('/tracking/home/panels')
        self.statements.clear()
        result = await self.get(path)
        self.assertEqual(len([s for s in self.statements if not s.startswith('SAVEPOINT')]), 1)
        self.assertEqual(result.pop('sidebar'), {'viewer_id': self.owner.id, 'username': self.owner.username,
                         'show_screen': True, 'show_playing': True, 'show_achievements': True,
                         'playing_label': 'In Progress'})
        self.assertEqual(result, legacy)

        preferences = await self.db.get(TrackingPreferences, self.owner.id)
        preferences.show_movies_series = False
        preferences.show_game_achievements = False
        settings = await self.db.scalar(select(UserSettings).where(UserSettings.user_id == self.owner.id))
        settings.preferences = {'list_categories': {'game': {'hidden': ['playing'], 'labels': {'playing': 'Now Playing'}}}}
        await self.db.commit()
        result = await self.get(path)
        self.assertFalse(result['sidebar']['show_screen'])
        self.assertFalse(result['sidebar']['show_playing'])
        self.assertFalse(result['sidebar']['show_achievements'])
        self.assertEqual(result['sidebar']['playing_label'], 'Now Playing')
        self.assertEqual(result['progress'], {'entries': [], 'watching_count': 0})
        self.assertEqual(result['playing'], {'results': [], 'total': 0})

        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.friend)
        result = await self.get(path)
        self.assertEqual(result['sidebar']['viewer_id'], self.friend.id)
        self.assertFalse(result['sidebar']['show_playing'])
        self.assertEqual(result['progress']['entries'], [])
        self.friend.session_version += 1
        await self.db.commit()
        self.assertEqual((await self.client.get(path)).status_code, 401)

    async def test_quiet_page_context_matches_existing_routes_with_one_read_and_no_writes(self):
        value = await self.get('/auth/page-context')
        reads = [sql for sql in self.statements if not sql.startswith('SAVEPOINT')]
        self.assertEqual(len(reads), 1, reads)
        self.assertTrue(all(sql.lstrip().startswith('SELECT') for sql in reads))
        self.assertNotIn('media.', reads[-1])
        self.assertEqual(value['user'], await self.get('/auth/me'))
        self.assertEqual(value['settings'], await self.get('/auth/settings'))
        self.assertEqual(value['preferences'], await self.get('/tracking/preferences'))
        self.assertEqual(value['profile'], await self.get('/profile/me'))
        self.assertEqual(value['notifications'], await self.get('/tracking/notifications'))
        self.assertNotIn('trakt_access_token', value['settings'])
        self.assertEqual((await self.client.get('/auth/page-context')).headers['cache-control'], 'private, no-store')

    async def test_detail_context_preserves_title_and_reuses_authenticated_profile(self):
        from core.config import settings
        from models.profile import UserProfileData

        profile = await self.db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.owner.id))
        profile.minimum_movie_runtime = 90
        profile.excluded_categories = [27]
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='watching', notes='Mine'))
        await self.db.commit()
        context_path = '/auth/page-context?reuse_viewer=true&include_library_availability=true'
        title_path = f'/tracking/title/{self.movie.id}?episodes=false'
        combined_path = f'/auth/page-context/detail/title/{self.movie.id}'
        with patch.object(settings, 'movie_detail_read_model', False), patch('core.related_read_model.enabled', return_value=False):
            self.statements.clear()
            context, title = await self.get(context_path), await self.get(title_path)
            split = [sql for sql in self.statements if sql.lstrip().startswith(('SELECT', 'WITH'))]
            self.statements.clear()
            response = await self.client.get(combined_path)
            combined = [sql for sql in self.statements if sql.lstrip().startswith(('SELECT', 'WITH'))]
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            actual = response.json()
            self.assertEqual(actual.pop('detail'), {'status_code': 200, 'data': title})
            self.assertEqual(actual, context)
            self.assertLessEqual(len(combined), len(split) - 1)
            self.assertEqual(sum('FROM users ' in sql for sql in combined), 1)
            self.assertTrue(any('LEFT OUTER JOIN user_profiles' in sql for sql in split if 'FROM media ' in sql))
            self.assertFalse(any('LEFT OUTER JOIN user_profiles' in sql for sql in combined if 'FROM media ' in sql))
            reused = await self.get(f'{combined_path}?viewer_revision={context["viewer_revision"]}')
            self.assertIsNone(reused['profile'])
            self.assertEqual(reused['detail']['data'], title)

        self.assertEqual((await self.get('/auth/page-context/detail/title/2147483647'))['detail'],
                         {'status_code': 404, 'data': None})
        self.client.headers.pop('Authorization')
        self.client.headers['X-Api-Key'] = self.owner.api_key
        self.assertEqual((await self.client.get(combined_path)).status_code, 401)
        with patch.object(settings, 'movie_detail_read_model', False), patch('core.related_read_model.enabled', return_value=False):
            self.assertEqual((await self.get(title_path))['entry']['notes'], 'Mine')
        self.client.headers['Authorization'] = 'Bearer ' + create_access_token(
            self.owner.id, extra_claims={'type': 'device', 'scope': 'tracking:write'})
        self.assertEqual((await self.client.get(combined_path)).status_code, 403)
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.owner)
        self.owner.session_version += 1
        await self.db.commit()
        self.assertEqual((await self.client.get(combined_path)).status_code, 401)

    async def test_title_context_resolves_score_availability_without_an_extra_settings_read(self):
        self.movie.tmdb_id = 12345
        preferences = await self.db.scalar(select(UserSettings).where(UserSettings.user_id == self.owner.id))
        shared = await self.db.get(GlobalSettings, 1)
        combined = f'/auth/page-context/detail/title/{self.movie.id}'
        direct = f'/tracking/title/{self.movie.id}?episodes=false'
        known_revision = None
        for personal, global_key, ready, pending in (
            (None, '', False, False),
            ('', 'fixture-shared-score-key', False, True),
            ('fixture-personal-score-key', None, False, True),
            ('fixture-personal-score-key', None, True, False),
        ):
            with self.subTest(personal=bool(personal), global_key=bool(global_key), ready=ready):
                preferences.mdblist_api_key = personal
                shared.mdblist_api_key = global_key
                self.movie.external_scores_updated_at = datetime.now(timezone.utc).replace(tzinfo=None) if ready else None
                await self.db.commit()
                self.statements.clear()
                path = f'{combined}?viewer_revision={known_revision}' if known_revision else combined
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                payload = response.json()
                self.assertEqual(payload['detail']['data']['scores_pending'], pending)
                self.assertNotIn('fixture-personal-score-key', response.text)
                self.assertNotIn('fixture-shared-score-key', response.text)
                self.assertFalse(any(sql.lstrip().startswith(('SELECT user_settings.mdblist_api_key',
                                                              'SELECT global_settings.mdblist_api_key'))
                                     for sql in self.statements))
                self.assertEqual((await self.get(direct))['scores_pending'], pending)
                known_revision = payload['viewer_revision']

    async def test_seasons_fragment_uses_only_current_specials_policy_and_private_watch_state(self):
        from core.config import settings
        from core.tracking_episode_loading import fresh
        from models import User

        show = Show(tmdb_id=901011, title=self.show.title)
        self.db.add(show)
        await self.db.flush()
        episode = Media(media_type=MediaType.episode, title='Fixture Episode', tmdb_id=901012, show_id=show.id,
                        season_number=1, episode_number=1, release_date='2020-01-01')
        self.db.add(episode)
        self.show.tmdb_id = show.tmdb_id
        self.show.status = 'Ended'
        self.show.tmdb_data = {'tracking_catalogue_refreshed_at': datetime.now(timezone.utc).isoformat(),
            'tracking_episode_details_version': 1, 'tracking_episode_ids': [episode.tmdb_id],
            'seasons': [{'season_number': 0, 'episode_count': 0}, {'season_number': 1, 'episode_count': 1}]}
        await self.db.flush()
        self.db.add(WatchEvent(user_id=self.owner.id, media_id=episode.id, completed=True))
        prefs = await self.db.get(TrackingPreferences, self.owner.id)
        prefs.remove_specials_seasons = False
        await self.db.commit()
        self.assertTrue(fresh(self.show))
        path = f'/tracking/title/{self.show.id}/seasons'
        with patch.object(settings, 'series_detail_read_model', False):
            self.statements.clear()
            await self.get('/auth/page-context?reuse_viewer=true')
            original = await self.get(path)
            split = [sql for sql in self.statements if sql.lstrip().startswith(('SELECT', 'WITH'))]
            self.statements.clear()
            actual = await self.get(path + '-fragment')
            combined = [sql for sql in self.statements if sql.lstrip().startswith(('SELECT', 'WITH'))]
            self.assertLessEqual(len(combined), len(split) - 1)
            self.assertEqual(sum('FROM users ' in sql for sql in combined), 1)
            self.assertNotIn('users.password_hash', combined[0])
            self.assertNotIn('user_profiles', combined[0])
            self.assertEqual(actual['seasons'], original['seasons'])
            self.assertTrue(actual['seasons'][1]['episodes'][0]['watched'])
            self.assertTrue(actual['signed_in'])
            self.assertFalse(actual['remove_specials'])
            self.assertNotIn('overview', actual)
            self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.friend)
            visitor = await self.get(path + '-fragment')
            self.assertTrue(visitor['remove_specials'])
            self.assertFalse(visitor['seasons'][1]['episodes'][0]['watched'])
            await self.db.execute(User.__table__.update().where(User.id == self.friend.id).values(session_version=1))
            await self.db.commit()
            self.assertEqual((await self.client.get(path + '-fragment')).status_code, 401)
            self.client.headers.pop('Authorization')
            self.assertEqual((await self.client.get(path + '-fragment')).status_code, 401)
            global_settings = await self.db.get(GlobalSettings, 1)
            global_settings.enable_logged_out_navigation = True
            await self.db.commit()
            visitor = await self.get(path + '-fragment')
            self.assertFalse(visitor['signed_in'])
            self.assertFalse(visitor['seasons'][1]['episodes'][0]['watched'])

    async def test_feed_matches_inbox_reviews_retention_priority_and_empty_delivery_boundary(self):
        now = datetime.utcnow()
        for index, (kind, state, priority, age) in enumerate([
            ('conflict', 'pending', 'low', 30), ('rating_needed', 'pending', 'low', 30),
            ('updated', 'confirmed', 'low', 30), ('updated', 'confirmed', 'low', 1),
            ('outbound_pending', 'pending', 'low', 1), ('conflict', 'confirmed', 'low', 30),
            ('updated', 'confirmed', 'high', 30),
        ]):
            self.db.add(SyncReview(user_id=self.owner.id, media_id=self.movie.id, kind=kind, state=state,
                priority=priority, message=f'Notification {index}', created_at=now-timedelta(days=age, seconds=index)))
        await self.db.commit()
        light = await self.get('/tracking/notifications')
        self.assertEqual(len(light['results']), 5)
        self.assertEqual(light['outbound'], [])
        self.assertEqual(light, await self.get('/tracking/recent-events'))
        prefs = await self.db.get(TrackingPreferences, self.owner.id)
        prefs.low_priority_notifications = False
        await self.db.commit()
        self.assertEqual(await self.get('/tracking/notifications'), await self.get('/tracking/recent-events'))

    async def test_essential_context_does_not_wait_for_or_execute_optional_notifications(self):
        from unittest.mock import AsyncMock, patch
        with patch('core.notification_feed.notification_feed', AsyncMock(side_effect=RuntimeError('Unavailable'))) as optional:
            value = await self.get('/auth/page-context?include_notifications=false')
        self.assertIsNone(value['notifications'])
        optional.assert_not_awaited()
        self.assertEqual(sum(sql.startswith('SELECT') for sql in self.statements), 1)

    async def test_optional_notification_failure_does_not_discard_valid_account_context(self):
        from unittest.mock import AsyncMock, patch
        identifier = self.owner.id
        with patch('core.notification_feed.notification_feed', AsyncMock(side_effect=RuntimeError('Unavailable'))):
            with self.assertLogs('routers.auth', level='ERROR'):
                value = await self.get('/auth/page-context')
        self.assertEqual(value['user']['id'], identifier)
        self.assertFalse(value['preferences']['combine_lists'])
        self.assertIsNone(value['notifications'])

    async def test_source_query_failure_does_not_discard_valid_account_context(self):
        from unittest.mock import patch

        with patch('core.notification_feed.notification_source_columns', return_value=(literal_column('1 / 0'),)):
            with self.assertLogs('routers.auth', level='ERROR'):
                value = await self.get('/auth/page-context?include_library_availability=true')
        self.assertEqual(value['user']['username'], self.owner.username)
        self.assertFalse(value['preferences']['combine_lists'])
        self.assertFalse(value['has_streaming_library'])
        self.assertIsNone(value['notifications'])

    async def test_source_checks_keep_prompts_current_across_sessions_and_expiry(self):
        from unittest.mock import patch

        now = datetime(2026, 12, 4, 12)
        read_token = create_session_token(self.owner, oidc_auth_time=1)
        writer = {'Authorization': 'Bearer ' + create_session_token(self.owner, oidc_auth_time=2)}
        self.client.headers['Authorization'] = 'Bearer ' + read_token
        path = '/auth/page-context'
        notice = SyncReview(user_id=self.owner.id, kind='new_season_release_date', state='pending', priority='low',
                            media_id=self.movie.id, message='Season release date', created_at=now)
        draft = NetflixImportSession(id='page-context-draft', user_id=self.owner.id, status='review',
                                     expires_at=now+timedelta(seconds=30))
        self.db.add_all([notice, draft])
        await self.db.commit()
        with patch('routers.auth.datetime', wraps=datetime) as clock:
            clock.now.return_value = now
            value = (await self.get(path))['notifications']
            self.assertEqual([event['kind'] for event in value['results']], ['import_ready', 'new_season_release_date'])
            self.assertEqual(value['results'][1]['media']['id'], self.movie.id)
            response = await self.client.delete(f'/tracking/recent-events/{notice.id}', headers=writer)
            self.assertEqual(response.status_code, 200, response.text)
            clock.now.return_value = now + timedelta(seconds=31)
            self.statements.clear()
            self.assertEqual((await self.get(path))['notifications'], {'pending': 0, 'results': [], 'outbound': []})
            self.assertEqual(sum(sql.startswith('SELECT') for sql in self.statements), 1)

    async def test_library_availability_is_opt_in_current_and_viewer_scoped(self):
        context = '/auth/page-context?include_notifications=false'
        path = context + '&include_library_availability=true'
        self.assertIsNone((await self.get(context))['has_streaming_library'])
        self.assertFalse((await self.get(path))['has_streaming_library'])
        connection = MediaServerConnection(user_id=self.owner.id, type='stremio',
                                           name='Fixture library', url='http://localhost', token='fixture-token')
        self.db.add(connection)
        await self.db.commit()
        self.statements.clear()
        value = await self.get(path)
        self.assertTrue(value['has_streaming_library'])
        self.assertNotIn('fixture-token', str(value))
        selects = [sql for sql in self.statements if sql.startswith('SELECT')]
        self.assertEqual(len(selects), 1)
        self.assertNotIn('media_server_connections.token', selects[-1])

        self.statements.clear()
        visitor = await self.get(context + '&library_profile=' + self.friend.username)
        self.assertIsNone(visitor['has_streaming_library'])
        self.assertTrue(any('CASE WHEN (users.username' in sql for sql in self.statements))
        owner = await self.get(context + '&library_profile=' + self.owner.username)
        self.assertTrue(owner['has_streaming_library'])

        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.friend)
        self.assertFalse((await self.get(path))['has_streaming_library'])
        await self.db.delete(connection)
        await self.db.commit()
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.owner)
        self.assertFalse((await self.get(path))['has_streaming_library'])

    async def test_feed_uses_sync_job_headers_for_failure_alerts_and_respects_recovery(self):
        for index in range(2):
            self.db.add(SyncJob(user_id=self.owner.id, source=CollectionSource.trakt, status=SyncStatus.failed,
                stats={'large_history': 'x'*30000}, error_message='Provider unavailable',
                updated_at=datetime.utcnow()-timedelta(seconds=index)))
        await self.db.commit()
        self.statements.clear()
        light = await self.get('/tracking/notifications')
        self.assertEqual(light['results'][0]['kind'], 'connection_failure')
        self.assertTrue(all('sync_jobs.stats' not in sql and 'sync_jobs.warnings' not in sql for sql in self.statements))
        self.assertEqual(light, await self.get('/tracking/recent-events'))
        self.statements.clear()
        self.assertEqual(light, (await self.get('/auth/page-context'))['notifications'])
        self.assertEqual(sum(sql.startswith('SELECT') for sql in self.statements), 2)
        self.db.add(SyncJob(user_id=self.owner.id, source=CollectionSource.trakt, status=SyncStatus.completed))
        await self.db.commit()
        self.assertEqual((await self.get('/tracking/notifications'))['results'], [])

    async def test_preferences_and_revocation_are_fresh_and_scoped_to_viewer(self):
        first = await self.get('/auth/page-context')
        response = await self.client.patch('/tracking/preferences', json={'combine_lists': True, 'show_new_ratings_popup': False})
        self.assertEqual(response.status_code, 200, response.text)
        second = await self.get('/auth/page-context')
        self.assertFalse(first['preferences']['combine_lists'])
        self.assertTrue(second['preferences']['combine_lists'])
        self.assertFalse(second['preferences']['show_new_ratings_popup'])
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.friend)
        other = await self.get('/auth/page-context')
        self.assertEqual(other['user']['id'], self.friend.id)
        self.assertTrue(other['preferences']['combine_lists'])
        self.assertEqual(other['notifications']['results'], [])
        self.friend.session_version += 1
        await self.db.commit()
        self.assertEqual((await self.client.get('/auth/page-context')).status_code, 401)

    async def test_context_revision_reuses_projection_and_rechecks_writes_and_authority(self):
        path = '/auth/page-context?reuse_viewer=true'
        first = await self.get(path)
        self.assertIsNotNone(first['viewer_revision'])
        self.assertEqual(set(first['settings']), {
            'blur_explicit', 'time_format_24h', 'has_rpdb_key',
            'radarr_customize_on_add', 'sonarr_customize_on_add',
        })
        hint = path + '&viewer_revision=' + first['viewer_revision']
        self.statements.clear()
        repeated = await self.get(hint)
        self.assertEqual(repeated['viewer_revision'], first['viewer_revision'])
        self.assertIsNone(repeated['profile'])
        self.assertIsNone(repeated['preferences'])
        self.assertIsNone(repeated['settings'])
        self.assertEqual(repeated['notifications'], first['notifications'])
        self.assertEqual(sum(sql.startswith('SELECT') for sql in self.statements), 1)

        writer = {'Authorization': 'Bearer ' + create_session_token(self.owner, oidc_auth_time=3)}
        change = await self.client.patch('/tracking/preferences', json={'combine_lists': True}, headers=writer)
        self.assertEqual(change.status_code, 200, change.text)
        second = await self.get(hint)
        self.assertNotEqual(second['viewer_revision'], first['viewer_revision'])
        self.assertTrue(second['preferences']['combine_lists'])
        profile = await self.client.patch('/profile/me', json={'country': 'DE'}, headers=writer)
        self.assertEqual(profile.status_code, 200, profile.text)
        third = await self.get(path + '&viewer_revision=' + second['viewer_revision'])
        self.assertEqual(third['profile']['country'], 'DE')
        self.assertNotEqual(third['viewer_revision'], second['viewer_revision'])
        settings = await self.client.patch('/auth/settings', json={'time_format_24h': True}, headers=writer)
        self.assertEqual(settings.status_code, 200, settings.text)
        fourth = await self.get(path + '&viewer_revision=' + third['viewer_revision'])
        self.assertTrue(fourth['settings']['time_format_24h'])
        self.assertNotEqual(fourth['viewer_revision'], third['viewer_revision'])

        outsider = {'Authorization': 'Bearer ' + create_session_token(self.friend)}
        other = await self.client.get(hint, headers=outsider)
        self.assertEqual(other.status_code, 200, other.text)
        self.assertEqual(other.json()['user']['id'], self.friend.id)
        self.assertIsNotNone(other.json()['profile'])
        self.owner.session_version += 1
        await self.db.commit()
        self.assertEqual((await self.client.get(hint)).status_code, 401)

    async def test_statistics_context_reuses_viewer_but_checks_target_access(self):
        context = await self.get('/auth/page-context?reuse_viewer=true')
        value = await self.get(f'/auth/page-context/statistics/{self.friend.username}'
                               f'?reuse_viewer=true&viewer_revision={context["viewer_revision"]}')
        self.assertEqual(value['statistics'], {'status_code': 403, 'data': None})
        self.assertIsNone(value['profile'])
        self.assertIsNone(value['settings'])
        self.assertEqual(value['user']['id'], self.owner.id)

    async def test_page_context_rejects_non_session_tokens_and_invalid_versions(self):
        for claims, expected in (({'type': 'device'}, 403), ({'session_version': True}, 401),
                                 ({'session_version': 2**31}, 401)):
            self.client.headers['Authorization'] = 'Bearer ' + create_access_token(self.owner.id, extra_claims=claims)
            self.statements.clear()
            self.assertEqual((await self.client.get('/auth/page-context?reuse_viewer=true')).status_code, expected)
            self.assertFalse(any(sql.startswith('SELECT') for sql in self.statements))

    async def test_browse_uses_one_settings_read_and_current_profile_for_session_and_api_key(self):
        from unittest.mock import AsyncMock, patch
        from models import GlobalSettings, UserProfileData

        profile = await self.db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.owner.id))
        profile.country = 'DE'
        profile.minimum_movie_runtime = 67
        profile.excluded_categories = [99]
        user_settings = await self.db.scalar(select(UserSettings).where(UserSettings.user_id == self.owner.id))
        user_settings.tmdb_api_key = 'fixture-personal-tmdb'
        user_settings.mdblist_api_key = 'fixture-personal-mdblist'
        global_settings = await self.db.get(GlobalSettings, 1)
        global_settings.tmdb_api_key = 'fixture-global-tmdb'
        global_settings.mdblist_api_key = 'fixture-global-mdblist'
        global_settings.show_anime = False
        await self.db.commit()

        path = '/tracking/browse?cinema=true&q=fixture'
        with patch('core.browse.browse_page', new_callable=AsyncMock, return_value={'results': []}) as browse:
            for headers in ({}, {'Authorization': '', 'X-Api-Key': self.owner.api_key}):
                self.statements.clear()
                response = await self.client.get(path, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.headers['cache-control'], 'private, no-store')
                self.assertEqual(sum(sql.startswith('SELECT') for sql in self.statements), 2)
                options = browse.await_args.kwargs
                self.assertEqual(options['region'], 'DE')
                self.assertEqual(options['cinema_country'], 'DE')
                self.assertEqual(options['min_runtime'], 67)
                self.assertEqual(options['excluded_genres'], [99])
                self.assertTrue(options['include_rereleases'])
                self.assertFalse(options['show_anime'])
                self.assertEqual(options['key'], 'fixture-personal-tmdb')
                self.assertEqual(options['mdblist_key'], 'fixture-global-mdblist')

            changed = await self.client.patch('/tracking/preferences', json={'include_rereleases': False},
                headers={'Authorization': 'Bearer ' + create_session_token(self.owner, oidc_auth_time=4)})
            self.assertEqual(changed.status_code, 200, changed.text)
            await self.get(path + '&region=US')
            self.assertEqual(browse.await_args.kwargs['cinema_country'], 'US')
            self.assertFalse(browse.await_args.kwargs['include_rereleases'])
            await self.get(path + '&include_rereleases=true&unfiltered=true')
            self.assertTrue(browse.await_args.kwargs['include_rereleases'])
            self.assertEqual(browse.await_args.kwargs['excluded_genres'], [])

            other = await self.client.get(path, headers={'Authorization': 'Bearer ' + create_session_token(self.friend)})
            self.assertEqual(other.status_code, 200, other.text)
            self.assertEqual(browse.await_args.kwargs['key'], 'fixture-global-tmdb')
            self.assertEqual(browse.await_args.kwargs['region'], 'US')

    async def test_browse_missing_global_settings_preserves_guest_and_account_fallbacks(self):
        from unittest.mock import AsyncMock, patch
        from models import GlobalSettings

        global_settings = await self.db.get(GlobalSettings, 1)
        await self.db.delete(global_settings)
        user_settings = await self.db.scalar(select(UserSettings).where(UserSettings.user_id == self.owner.id))
        user_settings.mdblist_api_key = 'fixture-personal-mdblist'
        await self.db.commit()
        with patch('core.browse.browse_page', new_callable=AsyncMock, return_value={'results': []}) as browse:
            denied = await self.client.get('/tracking/browse', headers={'Authorization': ''})
            self.assertEqual(denied.status_code, 401)
            browse.assert_not_awaited()
            await self.get('/tracking/browse')
            self.assertEqual(browse.await_args.kwargs['mdblist_key'], 'fixture-personal-mdblist')
            self.assertFalse(browse.await_args.kwargs['show_anime'])

    async def test_feed_keeps_the_existing_window_before_preference_filtering(self):
        now = datetime.utcnow()
        self.db.add_all([SyncReview(user_id=self.owner.id, kind='outbound_pending' if index < 100 else 'conflict',
            state='pending', priority='low', message='Queue window', created_at=now-timedelta(seconds=index))
            for index in range(101)])
        await self.db.commit()
        light = await self.get('/tracking/notifications')
        self.assertEqual(light['results'], [])
        full = await self.get('/tracking/recent-events')
        self.assertEqual(light['results'], full['results'])
        self.assertEqual(light['pending'], full['pending'])

    async def test_profile_projection_includes_avatar_and_cached_background(self):
        from models import GlobalSettings, UserProfileData
        profile = await self.db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.owner.id))
        profile.avatar_path = 'fixture.webp'
        profile.background_url = 'https://image.tmdb.org/t/p/original/fixture.jpg'
        settings = await self.db.get(GlobalSettings, 1)
        settings.image_cache_enabled = True
        await self.db.commit()
        value = await self.get('/auth/page-context')
        self.assertEqual(value['profile'], await self.get('/profile/me'))
        self.assertEqual(value['profile']['avatar_url'], f'/profile/avatar/{self.owner.id}')

    async def test_extending_retention_does_not_resurrect_expired_notices(self):
        self.db.add(SyncReview(user_id=self.owner.id, kind='updated', state='confirmed', priority='low',
            message='Expired', created_at=datetime.utcnow()-timedelta(days=10)))
        await self.db.commit()
        self.assertEqual((await self.get('/tracking/notifications'))['results'], [])
        response = await self.client.patch('/tracking/preferences', json={'low_priority_retention_days': 30})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.get('/tracking/notifications'))['results'], [])
