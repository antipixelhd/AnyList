"""Focused tracking API tests against an isolated transactional PostgreSQL fixture.

Set TRACKING_TEST_DATABASE_URL to the disposable local database; never production.
"""
import os
import copy
import unittest
from unittest.mock import AsyncMock, patch
from datetime import date, datetime, timedelta, timezone
from core.timestamps import milliseconds
from core.status_provenance import provider_changed_at
from types import SimpleNamespace

os.environ.setdefault('SECRET_KEY', 'local-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')
from core import server_sync
from core import scheduler
from core import outbound_sync
from core import settings_store
from core import nuvio_projection

import httpx
from fastapi import FastAPI
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from db import get_db
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user, get_optional_user_or_api_key, get_tracking_write_user
from models import User, UserSettings, UserProfileData, Media, GlobalSettings, Follow, WatchEvent, Collection, CollectionFile, Rating, Show, MediaServerConnection
from models.base import CollectionSource, MediaType, PrivacyLevel
from models.tracking import TrackedEntry, TrackingDeletion, TrackingDeliveryJob, StreamBaseline, StreamAction, SyncReview, TrackingPreferences, TrackingActivity, CloudBaseline, ProviderIgnore, CloudAction, WebPushSubscription
from models.streaming_library import StreamingLibraryIntent, StreamingLibraryDelivery
from models.sync import SyncJob, SyncStatus
from routers.tracking import router
from routers.season_tracking import router as season_tracking_router
from routers.push import router as push_router
from routers.comments import router as comments_router
from routers.profile import router as profile_router
from routers.ratings import router as ratings_router


class ProfileBioSchemaTests(unittest.TestCase):
    def test_bio_limit_accepts_5000_characters(self):
        from schemas import UserProfileUpdate

        update = UserProfileUpdate(bio='x' * 5000)
        self.assertEqual(len(update.bio), 5000)

    def test_bio_limit_rejects_more_than_5000_characters(self):
        from pydantic import ValidationError
        from schemas import UserProfileUpdate

        with self.assertRaises(ValidationError):
            UserProfileUpdate(bio='x' * 5001)

    def test_profile_color_accepts_rgb_hex_and_canonicalizes_case(self):
        from schemas import UserProfileUpdate

        self.assertEqual(UserProfileUpdate(profile_color='#C063FF').profile_color, '#c063ff')
        self.assertEqual(UserProfileUpdate(profile_color='#12aBcD').profile_color, '#12abcd')

    def test_profile_color_rejects_unsafe_or_incomplete_values(self):
        from pydantic import ValidationError
        from schemas import UserProfileUpdate

        for value in ('red', '#fff', '#12345678', 'rgb(192, 99, 255)', '#00000g', None):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                UserProfileUpdate(profile_color=value)


class InitialImportRatingGraceTests(unittest.TestCase):
    def test_only_completed_initial_imports_within_seven_days_are_quiet(self):
        from core.activity import suppress_initial_import_rating

        now = datetime(2026, 9, 23, 12)
        entry = SimpleNamespace(status='completed', initial_import_completed_at=now - timedelta(days=6))
        self.assertTrue(suppress_initial_import_rating(entry, now))
        self.assertFalse(suppress_initial_import_rating(entry, now + timedelta(days=1)))
        entry.status = 'watching'
        self.assertFalse(suppress_initial_import_rating(entry, now))
        entry.status = 'completed'
        entry.initial_import_completed_at = None
        self.assertFalse(suppress_initial_import_rating(entry, now))


@unittest.skipUnless(os.getenv('TRACKING_TEST_DATABASE_URL'), 'Requires disposable PostgreSQL database')
class TrackingApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(os.environ['TRACKING_TEST_DATABASE_URL'])
        self.connection = await self.engine.connect()
        self.transaction = await self.connection.begin()
        self.db = AsyncSession(bind=self.connection, expire_on_commit=False, join_transaction_mode='create_savepoint')
        self.owner = User(username='tracking-test-owner', email='tracking-owner@example.test', api_key='tracking-test-owner')
        self.friend = User(username='tracking-test-friend', email='tracking-friend@example.test', api_key='tracking-test-friend')
        self.db.add_all([self.owner,self.friend]); await self.db.flush()
        self.db.add(UserProfileData(user_id=self.owner.id, privacy_level=PrivacyLevel.public))
        self.db.add(UserProfileData(user_id=self.friend.id, privacy_level=PrivacyLevel.private))
        self.movie = Media(title='Fixture Film',media_type=MediaType.movie,release_date='2020-01-01')
        self.show = Media(title='Fixture Show',media_type=MediaType.series)
        self.db.add_all([self.movie,self.show]); await self.db.commit()
        settings = await self.db.get(GlobalSettings,1)
        if settings:
            settings.enable_logged_out_navigation = False
        else:
            settings = GlobalSettings(id=1, enable_logged_out_navigation=False)
            self.db.add(settings)
        await self.db.commit()
        self.viewer = self.owner
        app=FastAPI(); app.include_router(season_tracking_router); app.include_router(router,prefix='/tracking'); app.include_router(push_router,prefix='/push'); app.include_router(comments_router,prefix='/comments'); app.include_router(profile_router,prefix='/profile'); app.include_router(ratings_router,prefix='/ratings')
        async def session(): yield self.db
        app.dependency_overrides[get_db]=session
        app.dependency_overrides[get_current_user]=lambda:self.viewer
        app.dependency_overrides[get_tracking_write_user]=lambda:self.viewer
        app.dependency_overrides[get_current_user_or_api_key]=lambda:self.viewer
        app.dependency_overrides[get_optional_user]=lambda:self.viewer
        app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        self.app = app
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test')

        from core.streaming_library import dispatch_library_deliveries
        async def deliver_in_fixture(user_id, media_id):
            await dispatch_library_deliveries(self.db, user_id, media_id)
        self.delivery_patch=patch('core.streaming_library.deliver_library_intent', deliver_in_fixture)
        self.delivery_patch.start()
        self.local_outbound = AsyncMock()
        self.local_outbound_patch = patch(
            'core.local_outbound.dispatch_local_tracking_delta', self.local_outbound,
        )
        self.local_outbound_patch.start()
        self.queued_tracking_dispatch = AsyncMock()
        self.queued_tracking_dispatch_patch = patch(
            'core.local_outbound.dispatch_queued_tracking_actions', self.queued_tracking_dispatch,
        )
        self.queued_tracking_dispatch_patch.start()

    async def test_catalog_title_import_follows_anonymous_browsing_setting(self):
        self.movie.tmdb_id = 12345
        await self.db.commit()
        self.viewer = None
        with patch.object(settings_store, 'get_user_tmdb_key', AsyncMock(return_value='test-key')):
            blocked = await self.client.post('/tracking/catalog/movie/12345')
            self.assertEqual(blocked.status_code, 401, blocked.text)

            settings = await self.db.get(GlobalSettings, 1)
            settings.enable_logged_out_navigation = True
            await self.db.commit()
            allowed = await self.client.post('/tracking/catalog/movie/12345')
            self.assertEqual(allowed.status_code, 200, allowed.text)
            self.assertEqual(allowed.json(), {'id': self.movie.id})

    async def asyncTearDown(self):
        self.delivery_patch.stop()
        self.local_outbound_patch.stop()
        self.queued_tracking_dispatch_patch.stop()
        await self.client.aclose(); await self.db.close()
        await self.transaction.rollback(); await self.connection.close(); await self.engine.dispose()

    async def save(self, media, **body):
        return await self.client.patch(f'/tracking/entry/{media.id}',json=body)

    async def _create_clear_job(self, conn, scope):
        from core.streaming_clear import target_identity
        job = SyncJob(
            user_id=self.owner.id,
            source=CollectionSource.nuvio if conn.type == 'nuvio' else CollectionSource.stremio,
            status=SyncStatus.pending, connection_id=conn.id, job_type='clear',
            stats={'clear_scope': scope, 'target_identity': target_identity(conn)},
        )
        self.db.add(job)
        await self.db.commit()
        return job

    async def _run_clear_job_in_fixture_session(self, connection_id, job_id):
        from core import streaming_clear

        class _SessionContext:
            async def __aenter__(_self): return self.db
            async def __aexit__(_self, *_args): return False

        with patch.object(streaming_clear, 'AsyncSessionLocal', new=lambda: _SessionContext()):
            await streaming_clear.run_clear_data_job(self.owner.id, connection_id, job_id)

    async def test_favorites_can_be_reordered_and_profile_reads_saved_order(self):
        other = Media(title='Second Fixture Film', media_type=MediaType.movie)
        self.db.add(other)
        await self.db.flush()
        self.db.add_all([
            TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='planning', favorite=True),
            TrackedEntry(user_id=self.owner.id, media_id=other.id, status='planning', favorite=True),
        ])
        await self.db.commit()

        saved = await self.client.put('/tracking/favorites/order', json={'media_ids': [other.id, self.movie.id]})
        self.assertEqual(saved.status_code, 200, saved.text)
        profile = await self.client.get(f'/tracking/people/{self.owner.username}')
        self.assertEqual(profile.status_code, 200, profile.text)
        self.assertEqual([item['id'] for item in profile.json()['favorites']], [other.id, self.movie.id])

    async def test_favorite_order_rejects_missing_duplicate_and_nonfavorite_ids(self):
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='planning', favorite=True))
        await self.db.commit()
        for ids in ([], [self.show.id]):
            response = await self.client.put('/tracking/favorites/order', json={'media_ids': ids})
            self.assertEqual(response.status_code, 409, response.text)
        duplicate = await self.client.put('/tracking/favorites/order', json={'media_ids': [self.movie.id, self.movie.id]})
        self.assertEqual(duplicate.status_code, 422, duplicate.text)

    async def test_planning_rating_and_notes_follow_list_access(self):
        note = 'Public list note\nSecond line <script>plain text</script>'
        res=await self.save(self.movie,status='planning',manual_score=7.5,notes=note)
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json()['score'],7.5)
        self.assertIsNone(res.json()['start_date'])
        self.viewer=self.friend
        res=await self.client.get(f'/tracking/profile/{self.owner.username}/movie')
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json()['entries'][0]['notes'], note)
        self.assertNotIn('manual_score', res.json()['entries'][0])
        self.assertFalse(res.json()['owner'])

        self.viewer = None
        res = await self.client.get(f'/tracking/profile/{self.owner.username}/movie')
        self.assertEqual(res.status_code, 401, res.text)

        settings = await self.db.get(GlobalSettings, 1)
        settings.enable_logged_out_navigation = True
        await self.db.commit()
        self.viewer = None
        res = await self.client.get(f'/tracking/profile/{self.owner.username}/movie')
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()['entries'][0]['notes'], note)

        self.owner.profile.privacy_level = PrivacyLevel.private
        await self.db.commit()
        res = await self.client.get(f'/tracking/profile/{self.owner.username}/movie')
        self.assertEqual(res.status_code, 403, res.text)
        self.assertNotIn(note, res.text)

        self.viewer = self.friend
        res = await self.client.get(f'/tracking/profile/{self.owner.username}/movie')
        self.assertEqual(res.status_code, 403, res.text)
        self.viewer = self.owner
        res = await self.client.get(f'/tracking/profile/{self.owner.username}/movie')
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()['entries'][0]['notes'], note)

    async def test_anonymous_comment_reads_follow_instance_access_switch(self):
        self.viewer = None
        blocked = await self.client.get('/comments', params={'media_type': 'movie', 'tmdb_id': 1})
        self.assertEqual(blocked.status_code, 401, blocked.text)

        settings = await self.db.get(GlobalSettings, 1)
        settings.enable_logged_out_navigation = True
        await self.db.commit()
        allowed = await self.client.get('/comments', params={'media_type': 'movie', 'tmdb_id': 1})
        self.assertEqual(allowed.status_code, 200, allowed.text)

    async def test_public_profile_does_not_name_private_social_connections(self):
        self.db.add(Follow(follower_id=self.friend.id, following_id=self.owner.id))
        settings = await self.db.get(GlobalSettings, 1)
        settings.enable_logged_out_navigation = True
        await self.db.commit()

        self.viewer = None
        public = await self.client.get(f'/profile/{self.owner.id}')
        self.assertEqual(public.status_code, 200, public.text)
        self.assertEqual(public.json()['follower_count'], 1)
        self.assertEqual(public.json()['followers'], [])

        self.viewer = self.owner
        owner = await self.client.get(f'/profile/{self.owner.id}')
        self.assertEqual(owner.status_code, 200, owner.text)
        self.assertEqual(len(owner.json()['followers']), 1)
        self.assertEqual(owner.json()['followers'][0]['id'], self.friend.id)

    async def test_profile_search_and_follow_hide_legacy_private_profiles(self):
        friend_profile = await self.db.scalar(
            select(UserProfileData).where(UserProfileData.user_id == self.friend.id)
        )
        friend_profile.privacy_level = PrivacyLevel.friends_only
        await self.db.commit()

        hidden = await self.client.get('/profile/search', params={'q': self.friend.username})
        self.assertEqual(hidden.status_code, 200, hidden.text)
        self.assertEqual(hidden.json()['results'], [])
        blocked = await self.client.post(f'/profile/{self.friend.id}/follow')
        self.assertEqual(blocked.status_code, 404, blocked.text)

        # Mutual legacy follows must not make a friends-only profile public.
        self.db.add_all([
            Follow(follower_id=self.owner.id, following_id=self.friend.id),
            Follow(follower_id=self.friend.id, following_id=self.owner.id),
        ])
        await self.db.commit()
        profile_blocked = await self.client.get(f'/profile/{self.friend.id}')
        self.assertEqual(profile_blocked.status_code, 403, profile_blocked.text)

        friend_profile.privacy_level = PrivacyLevel.public
        await self.db.commit()
        visible = await self.client.get('/profile/search', params={'q': self.friend.username})
        self.assertEqual(visible.status_code, 200, visible.text)
        self.assertEqual(visible.json()['results'][0]['id'], self.friend.id)
        followed = await self.client.post(f'/profile/{self.friend.id}/follow')
        self.assertEqual(followed.status_code, 200, followed.text)

    async def test_public_profile_reports_reverse_follow_for_one_way_and_mutual_relationships(self):
        friend_profile = await self.db.scalar(
            select(UserProfileData).where(UserProfileData.user_id == self.friend.id)
        )
        friend_profile.privacy_level = PrivacyLevel.public
        await self.db.commit()

        async def profile_relationships():
            responses = [
                await self.client.get(f'/tracking/people/{self.friend.username}'),
                await self.client.get(f'/tracking/profile/{self.friend.username}/movie'),
                await self.client.get(f'/tracking/profile/{self.friend.username}/stats/summary'),
            ]
            for response in responses:
                self.assertEqual(response.status_code, 200, response.text)
            return [(response.json()['following'], response.json()['follows_you']) for response in responses]

        self.assertEqual(await profile_relationships(), [(False, False)] * 3)

        self.db.add(Follow(follower_id=self.friend.id, following_id=self.owner.id))
        await self.db.commit()
        self.assertEqual(await profile_relationships(), [(False, True)] * 3)

        follow = await self.client.post(f'/tracking/people/{self.friend.username}/follow')
        self.assertEqual(follow.status_code, 200, follow.text)
        self.assertEqual(await profile_relationships(), [(True, True)] * 3)

        unfollow = await self.client.delete(f'/tracking/people/{self.friend.username}/follow')
        self.assertEqual(unfollow.status_code, 200, unfollow.text)
        self.assertEqual(await profile_relationships(), [(False, True)] * 3)

        settings = await self.db.get(GlobalSettings, 1)
        settings.enable_logged_out_navigation = True
        await self.db.commit()
        self.viewer = None
        self.assertEqual(await profile_relationships(), [(False, False)] * 3)

    async def test_season_average_and_manual_restoration(self):
        self.assertEqual((await self.save(self.show,manual_score=9)).status_code,200)
        res=await self.save(self.show,season_scores={'1':6})
        self.assertEqual(res.status_code,409)
        await self.db.rollback()
        await self.db.refresh(self.show)
        await self.db.refresh(self.owner)
        res=await self.save(self.show,rating_mode='average',season_scores={'0':10,'1':6,'2':8,'3':0})
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json()['score'],7)
        self.assertEqual(res.json()['manual_score'],9)
        res=await self.save(self.show,season_scores={'1':0,'2':0})
        self.assertIsNone(res.json()['score'])
        res=await self.save(self.show,rating_mode='manual')
        self.assertEqual(res.json()['score'],9)

    async def test_title_and_season_tenths_and_movie_season_rejection(self):
        rated = await self.save(self.movie,manual_score=7.2)
        self.assertEqual(rated.status_code, 200, rated.text)
        self.assertEqual(rated.json()['score'], 7.2)
        self.assertEqual((await self.save(self.movie,manual_score=7.25)).status_code,422)
        season = await self.save(self.show,rating_mode='average',season_scores={'1':7.2})
        self.assertEqual(season.status_code, 200, season.text)
        self.assertEqual(season.json()['season_scores']['1'], 7.2)
        self.assertEqual((await self.save(self.show,season_scores={'1':7.25})).status_code,422)
        self.assertEqual((await self.save(self.movie,season_scores={'1':8})).status_code,422)

    async def test_catalog_search_tolerates_small_title_errors(self):
        self.movie.tmdb_data = {'vote_count': 250, 'popularity': 80, 'runtime': 100}
        await self.db.commit()
        # Exercise small spelling errors supported by indexed trigram matching;
        # the older fixture removed three letters and relied on a looser scan.
        for query in ('Fixture Flm', 'Fxture Film'):
            response=await self.client.get('/tracking/catalog',params={'media_type':'movie','q':query})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['results'][0]['id'],self.movie.id)

    async def test_catalog_search_recovers_remote_common_title_typos(self):
        from core import tmdb

        async def search(query, **_kwargs):
            if query == 'Mutiny':
                return {'results':[{'id':101,'title':'Mutiny','poster_path':'/mutiny.jpg','release_date':'2026-01-01','vote_count':250,'popularity':80,'runtime':100}]}
            if query == 'The Odyssey':
                return {'results':[{'id':102,'title':'The Odyssey','poster_path':'/odyssey.jpg','release_date':'2026-01-01','vote_count':250,'popularity':80,'runtime':100}]}
            return {'results':[]}

        with (patch('core.settings_store.get_user_tmdb_key', AsyncMock(return_value='fixture-key')),
              patch.object(tmdb, 'search_movies', side_effect=search)):
            mutany = await self.client.get('/tracking/catalog', params={'media_type':'movie','q':'Mutany'})
            odyssey = await self.client.get('/tracking/catalog', params={'media_type':'movie','q':'Thee Odyssey'})

        self.assertEqual(mutany.status_code, 200, mutany.text)
        self.assertEqual([row['title'] for row in mutany.json()['results']], ['Mutiny'])
        self.assertEqual(odyssey.status_code, 200, odyssey.text)
        self.assertEqual([row['title'] for row in odyssey.json()['results']], ['The Odyssey'])

    async def test_manual_completed_only_defaults_finish(self):
        res=await self.save(self.movie,status='completed')
        self.assertEqual(res.status_code,200,res.text)
        self.assertIsNone(res.json()['start_date'])
        self.assertEqual(res.json()['finish_date'],datetime.now(timezone.utc).date().isoformat())
        res=await self.save(self.movie,finish_date=None)
        self.assertIsNone(res.json()['finish_date'])
        res=await self.save(self.movie,status='completed')
        self.assertIsNone(res.json()['finish_date'])
        prompts=(await self.db.execute(select(SyncReview).where(SyncReview.kind=='rating_needed'))).scalars().all()
        self.assertEqual(prompts,[])

    async def test_web_push_subscription_is_scoped_to_current_user(self):
        body={'endpoint':'https://push.example.test/subscription/fixture','keys':{'p256dh':'p'*80,'auth':'a'*24}}
        created=await self.client.post('/push/subscriptions',json=body)
        self.assertEqual(created.status_code,200,created.text)
        status=await self.client.get('/push/status')
        self.assertEqual(status.json(),{'enabled':True,'subscriptions':1})
        row=(await self.db.execute(select(WebPushSubscription))).scalar_one()
        self.assertEqual(row.user_id,self.owner.id)
        removed=await self.client.request('DELETE','/push/subscriptions',json=body)
        self.assertEqual(removed.status_code,200,removed.text)
        self.assertFalse((await self.client.get('/push/status')).json()['enabled'])

    async def test_rating_push_dispatches_cover_and_deep_link_once(self):
        from core.web_push import dispatch_rating_pushes
        self.movie.poster_path='/fixture-poster.jpg'
        self.db.add_all([
            TrackedEntry(user_id=self.owner.id,media_id=self.movie.id,status='completed',rating_mode='manual',season_scores={},progress=0,favorite=False,rewatch_count=0),
            WebPushSubscription(user_id=self.owner.id,endpoint='https://push.example.test/fixture',p256dh='p'*80,auth='a'*24),
            SyncReview(user_id=self.owner.id,media_id=self.movie.id,provider='trakt',kind='rating_needed',state='confirmed',priority='low',message='Fixture Film completed. Rate now!',payload={'push_state':'pending','delivered_subscription_ids':[]}),
        ])
        await self.db.commit()
        with patch('core.web_push.asyncio.to_thread',new=AsyncMock()) as deliver:
            stats=await dispatch_rating_pushes(self.db)
            await dispatch_rating_pushes(self.db)
        self.assertEqual(stats['sent'],1)
        deliver.assert_awaited_once()
        payload=deliver.await_args.args[2]
        self.assertEqual(payload['url'],f'/title/{self.movie.id}?rate=1')
        self.assertEqual(payload['icon'],'https://image.tmdb.org/t/p/w500/fixture-poster.jpg')

    async def test_zero_clears_score_and_activity_groups(self):
        await self.save(self.movie,manual_score=8,status='watching')
        res=await self.save(self.movie,manual_score=0,status='paused')
        self.assertIsNone(res.json()['score'])
        profile=await self.client.get(f'/tracking/people/{self.owner.username}')
        self.assertEqual(len(profile.json()['recent_activity']),1)
        self.assertEqual(profile.json()['recent_activity'][0]['status'],'paused')
        self.assertEqual((await self.client.get('/tracking/activity')).json()['results'],[])

    async def test_history_import_uses_first_completed_movie_watch_date(self):
        from core.tracking_import import import_tracking_history

        self.db.add(WatchEvent(user_id=self.owner.id, media_id=self.movie.id,
                               completed=False, watched_at=datetime(2019, 1, 1)))
        for watched_at in (datetime(2022, 6, 4), datetime(2020, 3, 2)):
            self.db.add(WatchEvent(user_id=self.owner.id, media_id=self.movie.id,
                                   completed=True, watched_at=watched_at))
        await self.db.commit()
        self.assertEqual(await import_tracking_history(self.db, self.owner.id), 1)
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id, TrackedEntry.media_id == self.movie.id))).scalar_one()
        self.assertEqual(entry.finish_date, date(2020, 3, 2))

    async def test_initial_import_completion_suppresses_ratings_until_status_changes(self):
        from core.tracking_import import import_tracking_history

        self.db.add(WatchEvent(user_id=self.owner.id, media_id=self.movie.id,
                               completed=True, watched_at=datetime.now(timezone.utc).replace(tzinfo=None)))
        await self.db.commit()
        self.assertEqual(await import_tracking_history(self.db, self.owner.id, initial_import=True), 1)
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id, TrackedEntry.media_id == self.movie.id))).scalar_one()
        self.assertEqual(entry.status, 'completed')
        self.assertIsNotNone(entry.initial_import_completed_at)
        self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'], [])
        self.db.add(Follow(follower_id=self.friend.id, following_id=self.owner.id))
        await self.db.commit()

        rated = await self.client.post('/ratings', json={
            'media_id': self.movie.id, 'media_type': 'movie', 'rating': 7.5,
        })
        self.assertEqual(rated.status_code, 200, rated.text)
        edited = await self.save(self.movie, manual_score=8)
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'], [])
        self.viewer = self.friend
        self.assertEqual((await self.client.get('/tracking/activity')).json()['results'], [])
        self.viewer = self.owner

        changed = await self.save(self.movie, status='watching')
        self.assertEqual(changed.status_code, 200, changed.text)
        await self.db.refresh(entry)
        self.assertIsNone(entry.initial_import_completed_at)
        rated_again = await self.client.post('/ratings', json={
            'media_id': self.movie.id, 'media_type': 'movie', 'rating': 9,
        })
        self.assertEqual(rated_again.status_code, 200, rated_again.text)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity[0]['status'], 'watching')
        self.assertEqual(activity[0]['score'], 9)
        self.assertTrue(activity[0]['payload']['rating_changed'])
        self.viewer = self.friend
        followed = (await self.client.get('/tracking/activity')).json()['results']
        self.assertEqual(len(followed), 1)
        self.assertEqual(followed[0]['score'], 9)

    async def test_initial_import_rating_grace_expires_after_seven_days(self):
        imported_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7, seconds=1)
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='completed',
                             rating_mode='manual', season_scores={}, progress=1, favorite=False,
                             rewatch_count=0, initial_import_completed_at=imported_at)
        self.db.add(entry)
        await self.db.commit()
        rated = await self.save(self.movie, manual_score=7)
        self.assertEqual(rated.status_code, 200, rated.text)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity[0]['score'], 7)
        self.assertTrue(activity[0]['payload']['rating_changed'])

    async def test_rating_activity_retains_first_rating_during_cooldown_then_marks_later_change(self):
        self.assertEqual((await self.save(self.movie, status='watching')).status_code, 200)
        first = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'][0]
        self.assertFalse(first['payload'].get('rating_changed', False))

        self.assertEqual((await self.save(self.movie, manual_score=7)).status_code, 200)
        self.assertEqual((await self.save(self.movie, manual_score=8)).status_code, 200)
        today = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(today), 1)
        self.assertEqual(today[0]['score'], 8)
        self.assertTrue(today[0]['payload']['rating_changed'])
        self.assertTrue(today[0]['payload']['rating_first'])
        self.assertNotIn('previous_score', today[0]['payload'])

        row = (await self.db.execute(select(TrackingActivity).where(
            TrackingActivity.user_id == self.owner.id,
            TrackingActivity.media_id == self.movie.id,
        ))).scalar_one()
        row.created_at -= timedelta(days=4)
        row.payload = {**row.payload, 'first_rated_at': row.created_at.isoformat(),
                       'window_started_at': row.created_at.isoformat()}
        await self.db.commit()

        self.assertEqual((await self.save(self.movie, status='completed', manual_score=9)).status_code, 200)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(activity), 2)
        self.assertEqual(activity[0]['score'], 9)
        self.assertTrue(activity[0]['payload']['rating_changed'])
        self.assertFalse(activity[0]['payload'].get('rating_first', False))
        self.assertEqual(activity[0]['payload']['previous_score'], 8)
        self.assertTrue(activity[0]['payload']['status_changed'])

    async def test_completed_rating_correction_preserves_original_card_time_and_order(self):
        from core.activity import record_daily_activity

        start = datetime(2026, 10, 1, 10)
        original = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                             status='completed', score=6, status_changed=True,
                                             rating_changed=True, now=start)
        await self.db.commit()
        other = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                          status='watching', score=None, episodes_watched=1,
                                          now=start + timedelta(days=1))
        await self.db.commit()
        corrected = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                              status='completed', score=8, previous_score=6,
                                              rating_changed=True, now=start + timedelta(hours=48))
        await self.db.commit()
        self.assertEqual(corrected.id, original.id)
        self.assertEqual(original.created_at, start)
        self.assertEqual(original.payload['first_rated_at'], start.isoformat())
        self.assertNotIn('previous_score', original.payload)
        cards = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual([card['media']['id'] for card in cards], [other.media_id, original.media_id])
        self.assertEqual(cards[1]['score'], 8)
        changed = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                             status='completed', score=9, previous_score=8,
                                             rating_changed=True, now=start + timedelta(hours=72))
        await self.db.commit()
        self.assertNotEqual(changed.id, original.id)
        self.assertEqual(original.score, 8)
        self.assertFalse(changed.payload['rating_first'])
        self.assertEqual(changed.payload['previous_score'], 8)

    async def test_rating_cooldown_starts_when_rated_not_when_activity_window_starts(self):
        from core.activity import record_daily_activity

        start = datetime(2026, 10, 1, 10)
        await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                    status='watching', score=None, episodes_watched=1, now=start)
        await self.db.commit()
        first = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                           status='watching', score=6, rating_changed=True,
                                           now=start + timedelta(hours=23))
        await self.db.commit()
        corrected = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                               status='watching', score=8, previous_score=6,
                                               rating_changed=True, now=start + timedelta(hours=25))
        await self.db.commit()
        self.assertEqual(corrected.id, first.id)
        self.assertEqual(first.created_at, start + timedelta(hours=23))
        self.assertEqual(first.payload['window_started_at'], start.isoformat())
        self.assertEqual(first.payload['first_rated_at'], (start + timedelta(hours=23)).isoformat())
        self.assertEqual(first.score, 8)
        self.assertNotIn('previous_score', first.payload)
        changed = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                             status='watching', score=9, previous_score=8,
                                             rating_changed=True, now=start + timedelta(hours=47))
        await self.db.commit()
        self.assertNotEqual(changed.id, first.id)

    async def test_episode_progress_during_rating_cooldown_keeps_independent_cards(self):
        from core.activity import record_daily_activity, record_progress_activity

        start = datetime(2026, 10, 1, 10)
        original = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                             status='watching', score=None, episodes_watched=1, now=start)
        await self.db.commit()
        await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                    status='watching', score=6, rating_changed=True,
                                    now=start + timedelta(hours=23))
        await self.db.commit()
        with patch('core.activity.series_activity_span', new=AsyncMock(return_value=('S1E2', 'S1E2', []))):
            current = await record_progress_activity(self.db, user_id=self.owner.id, media=self.show,
                                                    previous_progress=1, progress=2, status='watching', score=8,
                                                    previous_score=6, rating_changed=True,
                                                    now=start + timedelta(hours=25))
            await self.db.commit()
        self.assertNotEqual(current.id, original.id)
        self.assertEqual(current.payload['episodes_watched'], 1)
        self.assertFalse(current.payload['rating_changed'])
        self.assertEqual(original.score, 8)
        self.assertEqual(original.payload['episodes_watched'], 1)
        self.assertEqual(original.created_at, start + timedelta(hours=23))
        self.assertNotIn('previous_score', original.payload)

    async def test_rating_cooldown_duration_uses_current_status(self):
        from core.activity import record_daily_activity

        start = datetime(2026, 10, 1, 10)
        for status, duration in (('watching', 24), ('paused', 24), ('planning', 24),
                                 ('completed', 72), ('dropped', 72)):
            with self.subTest(status=status):
                await self.db.execute(delete(TrackingActivity))
                first = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                                   status=status, score=6, rating_changed=True, now=start)
                await self.db.commit()
                corrected = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                                       status=status, score=7, previous_score=6,
                                                       rating_changed=True, now=start + timedelta(hours=duration - 1))
                await self.db.commit()
                self.assertEqual(corrected.id, first.id)
                changed = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                                     status=status, score=8, previous_score=7,
                                                     rating_changed=True, now=start + timedelta(hours=duration))
                await self.db.commit()
                self.assertNotEqual(changed.id, first.id)
        await self.db.execute(delete(TrackingActivity))
        first = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                           status='watching', score=6, rating_changed=True, now=start)
        await self.db.commit()
        extended = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                              status='completed', score=7, previous_score=6,
                                              rating_changed=True, now=start + timedelta(hours=48))
        await self.db.commit()
        self.assertEqual(extended.id, first.id)
        shortened = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                               status='watching', score=8, previous_score=7,
                                               rating_changed=True, now=start + timedelta(hours=49))
        await self.db.commit()
        self.assertNotEqual(shortened.id, first.id)

    async def test_rating_removal_erases_recent_rated_and_changed_events_only(self):
        from core.activity import clear_recent_rating_activity

        now = datetime(2026, 10, 10, 10)
        old = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, status='completed', score=6,
                               payload={'rating_changed': True, 'previous_score': 5},
                               created_at=now - timedelta(days=7, seconds=1))
        boundary = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, status='completed', score=7,
                                    payload={'rating_changed': True}, created_at=now - timedelta(days=7))
        mixed = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, status='completed', score=8,
                                 payload={'status_changed': True, 'rating_changed': True, 'previous_score': 7,
                                          'first_rated_at': (now - timedelta(days=2)).isoformat()},
                                 created_at=now - timedelta(days=2))
        rated = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, status='completed', score=8,
                                 payload={'rating_first': True, 'rating_changed': True}, created_at=now - timedelta(days=1))
        changed = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, status='completed', score=9,
                                   payload={'rating_changed': True, 'previous_score': 8}, created_at=now)
        other_user = TrackingActivity(user_id=self.friend.id, media_id=self.movie.id, status='completed', score=9,
                                      payload={'rating_changed': True}, created_at=now)
        other_media = TrackingActivity(user_id=self.owner.id, media_id=self.show.id, status='completed', score=9,
                                       payload={'rating_changed': True}, created_at=now)
        self.db.add_all([old, boundary, mixed, rated, changed, other_user, other_media])
        await self.db.commit()
        await clear_recent_rating_activity(self.db, user_id=self.owner.id, media_id=self.movie.id, now=now)
        await self.db.commit()
        rows = (await self.db.execute(select(TrackingActivity))).scalars().all()
        self.assertEqual({row.id for row in rows}, {old.id, mixed.id, other_user.id, other_media.id})
        self.assertEqual(old.score, 6)
        self.assertEqual(old.payload['previous_score'], 5)
        self.assertIsNone(mixed.score)
        self.assertEqual(mixed.payload, {'status_changed': True})
        self.assertEqual(mixed.created_at, now - timedelta(days=2))

    async def test_rating_removal_and_restoration_starts_fresh_cooldown(self):
        from core.activity import record_daily_activity

        start = datetime(2026, 10, 1, 10)
        await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                    status='completed', score=6, rating_changed=True, now=start)
        await self.db.commit()
        removed = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                              status='completed', score=None, previous_score=6,
                                              rating_changed=True, now=start + timedelta(hours=2))
        await self.db.commit()
        self.assertIsNone(removed)
        self.assertEqual((await self.db.execute(select(TrackingActivity))).scalars().all(), [])
        restored = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                              status='completed', score=8, rating_changed=True,
                                              now=start + timedelta(hours=3))
        await self.db.commit()
        self.assertEqual(restored.payload['first_rated_at'], (start + timedelta(hours=3)).isoformat())
        self.assertTrue(restored.payload['rating_first'])
        self.assertNotIn('previous_score', restored.payload)

    async def test_rating_delete_endpoint_clears_tracked_score_and_activity(self):
        await self.client.post('/ratings', json={'media_id': self.movie.id, 'media_type': 'movie', 'rating': 8})
        deleted = await self.client.delete('/ratings', params={'media_id': self.movie.id, 'media_type': 'movie'})
        self.assertEqual(deleted.status_code, 200, deleted.text)
        entry = (await self.db.execute(select(TrackedEntry).where(TrackedEntry.media_id == self.movie.id))).scalar_one()
        self.assertIsNone(entry.manual_score)
        self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'], [])
        restored = await self.client.post('/ratings', json={'media_id': self.movie.id, 'media_type': 'movie', 'rating': 7})
        self.assertEqual(restored.status_code, 200, restored.text)
        card = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'][0]
        self.assertTrue(card['payload']['rating_first'])

    async def test_clear_all_ratings_cleans_recent_activity_and_keeps_completion(self):
        await self.save(self.movie, status='completed', manual_score=8)
        await self.client.post('/ratings', json={'media_id': self.show.id, 'media_type': 'series', 'rating': 7})
        cleared = await self.client.delete('/ratings/all')
        self.assertEqual(cleared.status_code, 200, cleared.text)
        cards = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['status'], 'completed')
        self.assertIsNone(cards[0]['score'])
        self.assertFalse(cards[0]['payload'].get('rating_changed'))
        entries = (await self.db.execute(select(TrackedEntry))).scalars().all()
        self.assertTrue(all(entry.manual_score is None and not entry.season_scores for entry in entries))

    async def test_rating_api_marks_existing_score_change_and_omits_unchanged_rating(self):
        first = await self.client.post('/ratings', json={
            'media_id': self.show.id, 'media_type': 'series', 'rating': 7,
        })
        self.assertEqual(first.status_code, 200, first.text)
        first_activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertTrue(next(item for item in first_activity if item['media']['id'] == self.show.id)['payload']['rating_first'])

        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.movie.id,
                                 status='watching', rating_mode='manual', manual_score=7,
                                 season_scores={}, progress=0))
        self.db.add(Rating(user_id=self.owner.id, media_id=self.movie.id, rating=7))
        await self.db.commit()

        updated = await self.client.post('/ratings', json={
            'media_id': self.movie.id, 'media_type': 'movie', 'rating': 8,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        changed = next(item for item in activity if item['media']['id'] == self.movie.id)
        self.assertEqual(changed['payload']['previous_score'], 7)
        self.assertFalse(changed['payload'].get('rating_first', False))

        same = await self.client.post('/ratings', json={
            'media_id': self.movie.id, 'media_type': 'movie', 'rating': 8,
        })
        self.assertEqual(same.status_code, 200, same.text)
        rows = (await self.db.execute(select(TrackingActivity).where(
            TrackingActivity.user_id == self.owner.id,
            TrackingActivity.media_id == self.movie.id,
        ))).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].payload['previous_score'], 7)

        reverted = await self.client.post('/ratings', json={
            'media_id': self.movie.id, 'media_type': 'movie', 'rating': 7,
        })
        self.assertEqual(reverted.status_code, 200, reverted.text)
        remaining = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertFalse(any(item['media']['id'] == self.movie.id for item in remaining))

    async def test_reverting_rating_within_day_removes_net_change(self):
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.movie.id,
                                 status='watching', rating_mode='manual', manual_score=9,
                                 season_scores={}, progress=0))
        await self.db.commit()
        self.assertEqual((await self.save(self.movie, manual_score=8)).status_code, 200)
        changed = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(changed[0]['payload']['previous_score'], 9)
        self.assertEqual((await self.save(self.movie, manual_score=9)).status_code, 200)
        self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'], [])

        self.assertEqual((await self.save(self.movie, status='paused')).status_code, 200)
        self.assertEqual((await self.save(self.movie, manual_score=8)).status_code, 200)
        self.assertEqual((await self.save(self.movie, manual_score=9)).status_code, 200)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(activity), 1)
        self.assertTrue(activity[0]['payload']['status_changed'])
        self.assertFalse(activity[0]['payload']['rating_changed'])
        self.assertNotIn('previous_score', activity[0]['payload'])

    async def test_first_rating_returned_to_initial_score_keeps_rated_card_without_transition(self):
        self.assertEqual((await self.save(self.movie, manual_score=7)).status_code, 200)
        self.assertEqual((await self.save(self.movie, manual_score=8)).status_code, 200)
        self.assertEqual((await self.save(self.movie, manual_score=7)).status_code, 200)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(activity), 1)
        self.assertTrue(activity[0]['payload']['rating_first'])
        self.assertTrue(activity[0]['payload']['rating_changed'])
        self.assertNotIn('previous_score', activity[0]['payload'])

    async def test_status_reversal_removes_unqualified_daily_card(self):
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.movie.id,
                                 status='watching', rating_mode='manual', manual_score=9,
                                 season_scores={}, progress=0,
                                 start_date=date.today() - timedelta(days=10)))
        await self.db.commit()
        self.assertEqual((await self.save(self.movie, status='paused', manual_score=8)).status_code, 200)
        self.assertEqual((await self.save(self.movie, status='watching', manual_score=9)).status_code, 200)
        self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'], [])

    async def test_started_watching_requires_first_watching_transition(self):
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.movie.id,
                                 status='paused', rating_mode='manual', season_scores={}, progress=0,
                                 start_date=date.today() - timedelta(days=10)))
        await self.db.commit()
        self.assertEqual((await self.save(self.movie, status='watching')).status_code, 200)
        self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'], [])

        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.show.id,
                                 status='planning', rating_mode='manual', season_scores={}, progress=0))
        await self.db.commit()
        self.assertEqual((await self.save(self.show, status='watching')).status_code, 200)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity[0]['media']['id'], self.show.id)
        self.assertTrue(activity[0]['payload']['started_watching'])
        self.assertEqual((await self.save(self.show, status='planning')).status_code, 200)
        self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'], [])

    async def test_status_card_with_existing_score_has_no_rating_event(self):
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.movie.id,
                                 status='watching', rating_mode='manual', manual_score=8,
                                 season_scores={}, progress=0))
        await self.db.commit()
        self.assertEqual((await self.save(self.movie, status='paused')).status_code, 200)
        activity = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'][0]
        self.assertEqual(activity['score'], 8)
        self.assertFalse(activity['payload'].get('rating_changed', False))

    async def test_home_activity_contains_followed_public_profiles_only(self):
        # Keep both legacy rows on the same UTC day even when the test suite
        # runs near midnight; activity cards are grouped by UTC date.
        now=datetime.now(timezone.utc).replace(tzinfo=None, hour=12, minute=0, second=0, microsecond=0)
        owner_activity=TrackingActivity(user_id=self.owner.id,media_id=self.movie.id,status='watching',score=None)
        friend_activity=TrackingActivity(user_id=self.friend.id,media_id=self.movie.id,status='watching',score=None,
            payload={'episodes_watched':1},created_at=now-timedelta(hours=1))
        friend_latest=TrackingActivity(user_id=self.friend.id,media_id=self.movie.id,status='completed',score=8,
            payload={'rating_changed':True},created_at=now)
        friend_profile=(await self.db.execute(select(UserProfileData).where(UserProfileData.user_id==self.friend.id))).scalar_one()
        friend_profile.privacy_level=PrivacyLevel.public
        friend_profile.display_name='Friendly Viewer'
        friend_profile.avatar_path='friendly.png'
        self.db.add_all([owner_activity,friend_activity,friend_latest,Follow(follower_id=self.owner.id,following_id=self.friend.id)])
        await self.db.commit()
        payload=(await self.client.get('/tracking/activity')).json()
        results=payload['results']
        self.assertEqual([(row['username'],row['status']) for row in results],[(self.friend.username,'completed')])
        self.assertEqual(results[0]['user_id'],self.friend.id)
        self.assertEqual(results[0]['display_name'],'Friendly Viewer')
        self.assertTrue(results[0]['has_avatar'])
        self.assertEqual(results[0]['key'],f'{self.friend.id}:{self.movie.id}:{now.date().isoformat()}')
        self.assertEqual(results[0]['payload']['episodes_watched'],1)
        self.assertTrue(results[0]['payload']['rating_changed'])
        self.assertTrue(payload['cursor'])
        self.assertFalse(payload['has_more'])

    async def test_activity_cursor_replaces_and_raises_interleaved_daily_card(self):
        from core.activity import record_daily_activity
        friend_profile=(await self.db.execute(select(UserProfileData).where(UserProfileData.user_id==self.friend.id))).scalar_one()
        friend_profile.privacy_level=PrivacyLevel.public
        self.db.add(Follow(follower_id=self.owner.id,following_id=self.friend.id))
        # Cursor replacement retains the fixed card key across UTC midnight.
        start=datetime.now(timezone.utc).replace(tzinfo=None,hour=0,minute=0,second=0,microsecond=0)-timedelta(minutes=10)
        await record_daily_activity(self.db,user_id=self.friend.id,media_id=self.movie.id,status='watching',score=None,
                                    status_changed=True,now=start)
        await record_daily_activity(self.db,user_id=self.friend.id,media_id=self.show.id,status='watching',score=None,
                                    status_changed=True,now=start+timedelta(minutes=1))
        await self.db.commit()

        with patch('routers.tracking.datetime', wraps=datetime) as clock:
            clock.now.return_value=(start+timedelta(minutes=2)).replace(tzinfo=timezone.utc)
            initial=(await self.client.get('/tracking/activity')).json()
        self.assertEqual([row['media']['id'] for row in initial['results']],[self.show.id,self.movie.id])
        movie_key=next(row['key'] for row in initial['results'] if row['media']['id']==self.movie.id)

        await record_daily_activity(self.db,user_id=self.friend.id,media_id=self.movie.id,status='completed',score=8,
                                    status_changed=True,rating_changed=True,
                                    now=start+timedelta(minutes=10,seconds=1))
        await self.db.commit()
        delta=(await self.client.get('/tracking/activity',params={'cursor':initial['cursor']})).json()
        self.assertEqual(len(delta['results']),1)
        self.assertEqual(delta['results'][0]['key'],movie_key)
        self.assertEqual(delta['results'][0]['status'],'completed')
        self.assertEqual(delta['results'][0]['score'],8)
        latest=(await self.client.get('/tracking/activity')).json()['results']
        self.assertEqual([row['media']['id'] for row in latest],[self.movie.id,self.show.id])

        invalid=await self.client.get('/tracking/activity',params={'cursor':'not-a-cursor'})
        self.assertEqual(invalid.status_code,422)

    async def test_series_activity_breakdown_uses_the_card_owner_and_episode_order(self):
        profile = await self.db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.friend.id))
        profile.privacy_level = PrivacyLevel.public
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        self.db.add_all([
            Follow(follower_id=self.owner.id, following_id=self.friend.id),
            TrackedEntry(user_id=self.owner.id, media_id=self.show.id, manual_score=10, season_scores={'1': 10}),
            TrackedEntry(user_id=self.friend.id, media_id=self.show.id, manual_score=9,
                         season_scores={'10': 8, '1': 6, '3': None}, notes='private fixture note'),
            Rating(user_id=self.friend.id, media_id=self.show.id, season_number=2, rating=7.5, review='private fixture review'),
            Rating(user_id=self.friend.id, media_id=self.show.id, season_number=2, episode_order='tvdb:official', rating=8.5),
            TrackingActivity(user_id=self.owner.id, media_id=self.show.id, status='watching', score=8, created_at=now,
                             payload={'window_key':'self-series', 'rating_changed':True}),
            TrackingActivity(user_id=self.friend.id, media_id=self.show.id, status='watching', score=7, created_at=now,
                             payload={'window_key':'aired', 'episode_order':'tmdb:aired', 'rating_changed':True,
                                      'season_rating_group':True, 'season_ratings':{'2':7}, 'previous_score':6}),
            TrackingActivity(user_id=self.friend.id, media_id=self.show.id, status='watching', score=8, created_at=now,
                             payload={'window_key':'alternate', 'episode_order':'tvdb:official', 'rating_changed':True,
                                      'season_rating_group':True, 'season_ratings':{'2':8}}),
        ])
        await self.db.commit()

        feed = await self.client.get('/tracking/activity')
        person = await self.client.get(f'/tracking/people/{self.friend.username}')
        self.assertEqual(feed.status_code, 200, feed.text)
        self.assertEqual(person.status_code, 200, person.text)
        for response, field in [(feed, 'results'), (person, 'recent_activity')]:
            cards = {card['payload']['episode_order']: card for card in response.json()[field]}
            aired = cards['tmdb:aired']
            self.assertEqual(aired['score'], 7)
            self.assertEqual(aired['payload']['previous_score'], 6)
            self.assertEqual(aired['rating_breakdown'], {'series_score':9, 'season_scores':{'1':6, '2':7.5, '10':8}})
            self.assertEqual(cards['tvdb:official']['rating_breakdown'], {'series_score':9, 'season_scores':{'2':8.5}})
            self.assertNotIn('private fixture', response.text)
        title = await self.client.get(f'/tracking/title/{self.show.id}/social')
        self.assertEqual(title.status_code, 200, title.text)
        own, = title.json()['activities']
        self.assertEqual(own['score'], 8)
        self.assertEqual(own['rating_breakdown'], {'series_score':10, 'season_scores':{'1':10}})

    async def test_activity_fixed_window_crosses_midnight_and_survives_aging(self):
        from core.activity import record_daily_activity

        start = datetime(2026, 10, 1, 23, 30)
        row = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                        status='completed', score=None, status_changed=True, now=start)
        await self.db.commit()
        before = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'][0]
        updated = await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                            status='completed', score=8, rating_changed=True,
                                            now=start + timedelta(hours=23))
        await self.db.commit()
        self.assertEqual(updated.id, row.id)
        self.assertEqual(updated.payload['window_started_at'], start.isoformat())
        with patch('core.activity.datetime', wraps=datetime) as clock:
            clock.now.return_value = (start + timedelta(days=5)).replace(tzinfo=timezone.utc)
            cards = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['key'], before['key'])
        self.assertEqual(cards[0]['created_at'], (start + timedelta(hours=23)).isoformat())
        self.assertTrue(cards[0]['payload']['status_changed'])
        self.assertTrue(cards[0]['payload']['rating_changed'])
        self.assertEqual(cards[0]['score'], 8)

    async def test_activity_window_does_not_extend_with_each_event(self):
        from core.activity import record_daily_activity

        start = datetime(2026, 10, 1, 10)
        for hours in (0, 23, 46):
            await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.show.id,
                                        status='watching', score=None, episodes_watched=1,
                                        now=start + timedelta(hours=hours))
            await self.db.commit()
        cards = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual([card['payload']['episodes_watched'] for card in cards], [1, 2])
        self.assertEqual([card['payload']['window_started_at'] for card in cards],
                         [(start + timedelta(hours=46)).isoformat(), start.isoformat()])
        self.assertNotEqual(cards[0]['key'], cards[1]['key'])

    async def test_activity_exact_boundary_starts_distinct_card_on_same_date(self):
        from core.activity import record_daily_activity

        start = datetime(2026, 10, 1, 10)
        for hours in (0, 23, 24):
            await record_daily_activity(self.db, user_id=self.owner.id, media_id=self.movie.id,
                                        status='completed', score=hours, rating_changed=True,
                                        now=start + timedelta(hours=hours))
            await self.db.commit()
        cards = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
        self.assertEqual(len(cards), 2)
        self.assertEqual([card['score'] for card in cards], [24, 23])
        self.assertNotEqual(cards[0]['key'], cards[1]['key'])

    async def test_progress_window_has_independent_episode_baselines(self):
        from core.activity import record_progress_activity

        start = datetime(2026, 10, 1, 23, 30)
        with patch('core.activity.series_activity_span', new=AsyncMock(return_value=(None, None, []))):
            for previous, progress, hours in ((0, 1, 0), (1, 3, 23), (3, 4, 24), (4, 3, 25)):
                await record_progress_activity(self.db, user_id=self.owner.id, media=self.show,
                                               previous_progress=previous, progress=progress,
                                               status='watching', score=None,
                                               now=start + timedelta(hours=hours))
                await self.db.commit()
                cards = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity']
                self.assertEqual([card['payload']['episodes_watched'] for card in cards],
                                 [1] if hours == 0 else [3] if hours in (23, 25) else [1, 3])
        self.assertEqual(cards[0]['payload']['progress_start'], 0)
        self.assertEqual(cards[0]['payload']['progress'], 3)

    async def test_activity_never_claims_rated_without_a_score(self):
        friend_profile=(await self.db.execute(select(UserProfileData).where(UserProfileData.user_id==self.friend.id))).scalar_one()
        friend_profile.privacy_level=PrivacyLevel.public
        self.db.add_all([
            Follow(follower_id=self.owner.id,following_id=self.friend.id),
            TrackingActivity(user_id=self.friend.id,media_id=self.movie.id,status='completed',score=None,
                payload={'rating_changed':True}),
            TrackingActivity(user_id=self.friend.id,media_id=self.show.id,status='watching',score=7.5,
                payload={'rating_changed':True}),
        ])
        await self.db.commit()

        results=(await self.client.get('/tracking/activity')).json()['results']
        by_media={row['media']['id']:row for row in results}
        self.assertNotIn(self.movie.id, by_media)
        self.assertEqual(by_media[self.show.id]['score'],7.5)
        self.assertTrue(by_media[self.show.id]['payload']['rating_changed'])

    async def test_season_completion_encapsulates_its_progress_and_rating_only(self):
        self.show.tmdb_id = 456789
        self.show.tmdb_data = {
            'tracking_catalogue_refreshed_at': '2026-01-01T00:00:00',
            'tracking_episode_ids': [9101, 9102, 9201, 9202],
            'seasons': [
                {'season_number': 1, 'episode_count': 2},
                {'season_number': 2, 'episode_count': 3},
            ],
        }
        canonical = Show(title='Fixture Show', tmdb_id=self.show.tmdb_id)
        self.db.add(canonical); await self.db.flush()
        episodes = [
            Media(title='S1E1', media_type=MediaType.episode, tmdb_id=9101, show_id=canonical.id, season_number=1, episode_number=1, release_date='2025-01-01'),
            Media(title='S1E2', media_type=MediaType.episode, tmdb_id=9102, show_id=canonical.id, season_number=1, episode_number=2, release_date='2025-01-02'),
            Media(title='S2E1', media_type=MediaType.episode, tmdb_id=9201, show_id=canonical.id, season_number=2, episode_number=1, release_date='2026-01-01'),
            Media(title='S2E2', media_type=MediaType.episode, tmdb_id=9202, show_id=canonical.id, season_number=2, episode_number=2, release_date='2026-01-02'),
        ]
        self.db.add_all(episodes); await self.db.commit()

        self.assertEqual((await self.save(self.show, status='watching', progress=1)).status_code, 200)
        self.assertEqual((await self.save(self.movie, status='watching')).status_code, 200)
        self.assertEqual((await self.save(self.show, manual_score=8)).status_code, 200)
        self.assertEqual((await self.save(self.show, progress=4)).status_code, 200)

        rows = (await self.db.execute(select(TrackingActivity).where(
            TrackingActivity.user_id == self.owner.id, TrackingActivity.media_id == self.show.id))).scalars().all()
        self.assertEqual(len(rows), 2)
        completion = next(row for row in rows if row.payload.get('season_completion_id'))
        progress = next(row for row in rows if row.payload.get('episodes_watched'))
        self.assertEqual(completion.score, 8)
        self.assertEqual(completion.payload['finished_seasons'], [1])
        self.assertTrue(completion.payload['rating_changed'])
        self.assertEqual(progress.payload['episodes_watched'], 2)
        self.assertEqual(progress.payload['episode_positions'], ['S2E1', 'S2E2'])
        self.assertFalse(progress.payload.get('rating_changed'))

        # Rating first and a later status update still produce one daily card.
        await self.db.execute(delete(TrackingActivity).where(TrackingActivity.media_id == self.movie.id))
        await self.db.commit()
        self.assertEqual((await self.save(self.movie, manual_score=7.5)).status_code, 200)
        self.assertEqual((await self.save(self.movie, status='paused')).status_code, 200)
        movie_rows = (await self.db.execute(select(TrackingActivity).where(TrackingActivity.media_id == self.movie.id))).scalars().all()
        self.assertEqual(len(movie_rows), 1)
        self.assertTrue(movie_rows[0].payload['rating_changed'])
        self.assertTrue(movie_rows[0].payload['status_changed'])

    async def test_series_progress_correction_shrinks_then_removes_daily_card(self):
        self.show.tmdb_id = 456790
        canonical = Show(title='Fixture Show', tmdb_id=self.show.tmdb_id)
        self.db.add(canonical)
        await self.db.flush()
        episodes = [Media(title=f'S{season}E{number}', media_type=MediaType.episode,
                          tmdb_id=900000 + season * 100 + number, show_id=canonical.id,
                          season_number=season, episode_number=number, release_date='2025-01-01')
                    for season in range(1, 6) for number in range(1, 9)]
        self.show.tmdb_data = {
            'tracking_catalogue_refreshed_at': '2026-01-01T00:00:00',
            'tracking_episode_ids': [episode.tmdb_id for episode in episodes],
            'seasons': [{'season_number': season, 'episode_count': 8} for season in range(1, 6)],
        }
        self.db.add_all(episodes)
        await self.db.flush()
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.show.id,
                                 status='watching', progress=40, rating_mode='manual', season_scores={}))
        self.db.add_all(WatchEvent(user_id=self.owner.id, media_id=episode.id,
                                   completed=True, watched_at=None, provisional=True) for episode in episodes)
        await self.db.commit()

        self.assertEqual((await self.save(self.show, progress=38, confirm_rollback=True)).status_code, 200)
        activity_query = select(TrackingActivity).where(
            TrackingActivity.user_id == self.owner.id, TrackingActivity.media_id == self.show.id)
        self.assertEqual((await self.db.execute(activity_query)).scalars().all(), [])

        forward = await self.save(self.show, progress=40)
        self.assertEqual(forward.status_code, 200, forward.text)

        self.assertEqual(forward.json()['season_position'], 'S5E8')
        rows = (await self.db.execute(activity_query)).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].payload.get('season_completion_id'))
        self.assertFalse(rows[0].payload.get('episodes_watched'))
        self.assertEqual(rows[0].payload['absorbed_progress'][0]['episode_positions'], ['S5E7', 'S5E8'])
        self.assertEqual(rows[0].payload['finished_seasons'], [5])

        self.assertEqual((await self.save(self.show, progress=39, confirm_rollback=True)).status_code, 200)
        rows = (await self.db.execute(activity_query)).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].payload['episodes_watched'], 1)
        self.assertEqual(rows[0].payload['position_start'], 'S5E7')
        self.assertEqual(rows[0].payload['position'], 'S5E7')
        self.assertFalse(rows[0].payload.get('finished_seasons'))

        self.assertEqual((await self.save(self.show, progress=38, confirm_rollback=True)).status_code, 200)
        self.assertEqual((await self.db.execute(activity_query)).scalars().all(), [])

        self.assertEqual((await self.save(self.show, manual_score=8)).status_code, 200)
        self.assertEqual((await self.save(self.show, progress=39)).status_code, 200)
        self.assertEqual((await self.save(self.show, progress=38, confirm_rollback=True)).status_code, 200)
        rows = (await self.db.execute(activity_query)).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].payload['rating_changed'])
        self.assertFalse(rows[0].payload.get('episodes_watched'))
        self.assertFalse(rows[0].payload.get('finished_seasons'))

    async def test_imported_completed_progress_includes_provisional_episode_without_air_date(self):
        from core.activity import series_activity_details

        self.show.tmdb_id = 990777
        canonical = Show(title='Imported Fixture Show', tmdb_id=self.show.tmdb_id)
        self.db.add(canonical)
        await self.db.flush()
        episodes = [
            Media(title='S1E1', media_type=MediaType.episode, tmdb_id=990701,
                  show_id=canonical.id, season_number=1, episode_number=1, release_date='2024-01-01'),
            Media(title='S1E2', media_type=MediaType.episode, tmdb_id=990702,
                  show_id=canonical.id, season_number=1, episode_number=2, release_date='2024-01-02'),
            Media(title='S2E1', media_type=MediaType.episode, tmdb_id=990703,
                  show_id=canonical.id, season_number=2, episode_number=1, release_date='2024-11-01'),
            Media(title='S2E2', media_type=MediaType.episode, show_id=canonical.id,
                  season_number=2, episode_number=2,
                  tmdb_data={'source': 'netflix-import', 'tracking_import_released': True}),
        ]
        self.db.add_all(episodes)
        await self.db.flush()
        self.show.tmdb_data = {
            'tracking_catalogue_refreshed_at': '2026-01-01T00:00:00',
            'tracking_episode_ids': [990701, 990702, 990703],
            'tracking_import_episode_media_ids': [episodes[3].id],
            'seasons': [{'season_number': 1, 'episode_count': 2}, {'season_number': 2, 'episode_count': 2}],
        }
        self.db.add(TrackedEntry(user_id=self.owner.id, media_id=self.show.id,
                                 status='completed', progress=4, rating_mode='manual', season_scores={}))
        self.db.add_all(WatchEvent(user_id=self.owner.id, media_id=episode.id, completed=True,
                                   watched_at=None, provisional=True) for episode in episodes)
        await self.db.commit()

        profile = await self.client.get(f'/tracking/profile/{self.owner.username}/series')
        self.assertEqual(profile.status_code, 200, profile.text)
        profile_entry = next(row for row in profile.json()['entries'] if row['id'] == self.show.id)
        self.assertEqual(profile_entry['progress'], 4)
        self.assertEqual(profile_entry['season_position'], 'S2E2')
        self.assertEqual(profile_entry['progress_positions'], ['S1E1', 'S1E2', 'S2E1', 'S2E2'])

        position, finished = await series_activity_details(self.db, self.show, 4)
        self.assertEqual(position, 'S2E2')
        self.assertEqual(finished, [1, 2])

        detail = await self.save(self.show, progress=4)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()['season_position'], 'S2E2')

    async def test_profile_stats_separate_current_totals_from_dated_viewing(self):
        self.movie.runtime = 100
        self.movie.tmdb_data = {'genres': [{'name': 'Drama'}]}
        self.show.tmdb_data = {'genres': [{'name': 'Mystery'}]}
        canonical_show = Show(title='Fixture Show', tmdb_id=98765)
        self.db.add(canonical_show); await self.db.flush()
        episode = Media(title='Fixture Episode', media_type=MediaType.episode, show_id=canonical_show.id,
                        season_number=1, episode_number=1, runtime=45)
        self.db.add_all([
            episode,
            TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='completed', manual_score=8,
                         rating_mode='manual', season_scores={}, progress=0, favorite=False, rewatch_count=9),
            TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='watching', manual_score=7.5,
                         rating_mode='manual', season_scores={}, progress=1, favorite=False, rewatch_count=5),
        ])
        await self.db.flush()
        self.db.add_all([
            WatchEvent(user_id=self.owner.id, media_id=self.movie.id, completed=True,
                       watched_at=datetime(2025, 5, 4), play_count=2),
            WatchEvent(user_id=self.owner.id, media_id=episode.id, completed=True,
                       watched_at=datetime(2026, 1, 2), play_count=1),
            WatchEvent(user_id=self.owner.id, media_id=episode.id, completed=True,
                       watched_at=None, play_count=1),
        ])
        await self.db.commit()

        result = (await self.client.get(f'/tracking/profile/{self.owner.username}/stats/summary')).json()
        self.assertEqual(result['current']['statuses']['completed'], 1)
        self.assertEqual(result['current']['statuses']['watching'], 1)
        self.assertEqual(result['viewing']['unique_titles'], 2)
        self.assertEqual(result['viewing']['unique_episodes'], 1)
        self.assertEqual(result['viewing']['unique_seasons'], 1)
        self.assertEqual(result['viewing']['repeat_views'], 2)
        self.assertEqual(result['viewing']['estimated_watch_minutes'], 290)
        self.assertEqual(result['scores']['average'], 7.8)
        self.assertEqual([item['genre'] for item in result['genres']], ['Drama', 'Mystery'])
        self.assertEqual([item['month'] for item in result['activity']], ['2025-05', '2026-01', datetime.now().strftime('%Y-%m')])
        self.assertEqual(result['activity'][0]['movies'], 2)
        self.assertEqual(result['activity'][1]['episodes'], 1)

        year = (await self.client.get(f'/tracking/profile/{self.owner.username}/stats/summary', params={'year': 2026})).json()
        self.assertEqual(year['current']['total'], 2)
        self.assertEqual(year['viewing']['unique_titles'], 1)
        self.assertEqual(year['viewing']['estimated_watch_minutes'], 90)
        self.assertEqual(year['activity'], [{'month': '2026-01', 'movies': 0, 'episodes': 1},
                                            {'month': datetime.now().strftime('%Y-%m'), 'movies': 0, 'episodes': 1}])

    async def test_planning_excludes_existing_movie_and_episode_history_from_summary(self):
        self.movie.runtime = 100
        self.show.tmdb_id = 98766
        canonical_show = Show(title='Fixture Show', tmdb_id=self.show.tmdb_id)
        self.db.add(canonical_show)
        await self.db.flush()
        episode = Media(title='Episode', media_type=MediaType.episode, show_id=canonical_show.id, runtime=40)
        self.db.add(episode)
        entries = [TrackedEntry(user_id=self.owner.id, media_id=media.id, status='planning', progress=1,
                                rating_mode='manual', manual_score=8, season_scores={})
                   for media in (self.movie, self.show)]
        self.db.add_all(entries)
        await self.db.flush()
        self.db.add_all([WatchEvent(user_id=self.owner.id, media_id=media.id, completed=True,
                                   watched_at=datetime(2026, 1, 1), play_count=2)
                         for media in (self.movie, episode)])
        await self.db.commit()
        for status in ('planning', 'paused', 'dropped'):
            for current in entries:
                current.status = status
            await self.db.commit()
            data = (await self.client.get(f'/tracking/profile/{self.owner.username}/stats/summary')).json()
            with self.subTest(status=status):
                excluded = status == 'planning'
                self.assertEqual(data['current']['total'], 0 if excluded else 2)
                self.assertEqual(data['viewing']['unique_titles'], 0 if excluded else 2)
                self.assertEqual(data['viewing']['estimated_watch_minutes'], 0 if excluded else 280)
                self.assertEqual(data['scores']['rated'], 0 if excluded else 2)
                if excluded:
                    self.assertEqual(data['activity'], [])
                    self.assertEqual(data['genres'], [])

    async def test_private_profile_denied_even_to_an_admin_viewer(self):
        self.owner.is_admin=True
        res=await self.client.get(f'/tracking/profile/{self.friend.username}/movie')
        self.assertEqual(res.status_code,403)
        stats=await self.client.get(f'/tracking/profile/{self.friend.username}/stats/summary')
        self.assertEqual(stats.status_code,403)

    async def test_private_followed_scores_excluded(self):
        self.db.add(Follow(follower_id=self.owner.id,following_id=self.friend.id))
        self.db.add(TrackedEntry(user_id=self.friend.id,media_id=self.movie.id,status='completed',manual_score=9))
        await self.db.commit()
        res=await self.client.get(f'/tracking/title/{self.movie.id}')
        self.assertEqual(res.json()['friends'],[])
        self.assertIsNone(res.json()['friends_average'])

    async def test_cloud_first_import_requires_explicit_approval(self):
        from core.cloud_reconciliation import record_cloud_import, require_cloud_reconciliation

        baseline = await record_cloud_import(self.db, self.owner.id, 'trakt', {'ratings': 3})
        await self.db.commit()
        self.assertFalse(baseline.approved)
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.kind == 'initial_cloud_import',
        ))).scalars().all()
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].provider, 'trakt')
        with self.assertRaises(Exception) as blocked:
            await require_cloud_reconciliation(self.db, self.owner.id, 'trakt')
        self.assertEqual(getattr(blocked.exception, 'status_code', None), 409)

        res = await self.client.post(
            f'/tracking/recent-events/{reviews[0].id}',
            json={'action': 'confirm'},
        )
        self.assertEqual(res.status_code, 200, res.text)
        approved = (await self.db.execute(select(CloudBaseline).where(
            CloudBaseline.user_id == self.owner.id,
            CloudBaseline.provider == 'trakt',
        ))).scalar_one()
        self.assertTrue(approved.approved)
        await require_cloud_reconciliation(self.db, self.owner.id, 'trakt')

        await record_cloud_import(self.db, self.owner.id, 'trakt', {'ratings': 4})
        await self.db.commit()
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.kind == 'initial_cloud_import',
        ))).scalars().all()
        self.assertEqual(len(reviews), 1)

    async def test_ambiguous_cloud_rating_stays_local_until_resolved(self):
        from core.cloud_rating_reconciliation import reconcile_cloud_rating

        response = await self.save(self.movie, status='completed', manual_score=8.5)
        self.assertEqual(response.status_code, 200, response.text)
        rating = (await self.db.execute(select(Rating).where(
            Rating.user_id == self.owner.id,
            Rating.media_id == self.movie.id,
            Rating.season_number.is_(None),
        ))).scalar_one()
        existing = {(self.movie.id, None): rating}
        changed = {}

        echo = await reconcile_cloud_rating(
            self.db,
            provider='trakt',
            user_id=self.owner.id,
            media=self.movie,
            season_number=None,
            remote_score=9,
            remote_rated_at=datetime(2027, 1, 1),
            existing=existing,
            changed=changed,
        )
        self.assertEqual(echo, 'skipped')
        self.assertEqual(rating.rating, 8.5)

        outcome = await reconcile_cloud_rating(
            self.db,
            provider='trakt',
            user_id=self.owner.id,
            media=self.movie,
            season_number=None,
            remote_score=6,
            remote_rated_at=None,
            existing=existing,
            changed=changed,
        )
        await self.db.commit()
        self.assertEqual(outcome, 'conflict')
        self.assertEqual(rating.rating, 8.5)
        review = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.kind == 'rating_conflict',
        ))).scalar_one()
        self.assertEqual(review.previous_score, 8.5)
        self.assertEqual(review.proposed_score, 6)

        recent = await self.client.get('/tracking/recent-events')
        self.assertEqual(recent.status_code, 200, recent.text)
        event = next(item for item in recent.json()['results'] if item['id'] == review.id)
        self.assertEqual(event['previous_score'], 8.5)
        self.assertEqual(event['proposed_score'], 6)

        resolved = await self.client.post(
            f'/tracking/recent-events/{review.id}',
            json={'action': 'confirm'},
        )
        self.assertEqual(resolved.status_code, 200, resolved.text)
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(entry.manual_score, 6)
        await self.db.refresh(rating)
        self.assertEqual(rating.rating, 6)

    async def test_newer_cloud_rating_applies_but_calculated_show_requires_review(self):
        from core.cloud_rating_reconciliation import reconcile_cloud_rating

        movie_response = await self.save(self.movie, manual_score=8)
        self.assertEqual(movie_response.status_code, 200, movie_response.text)
        movie_rating = (await self.db.execute(select(Rating).where(
            Rating.user_id == self.owner.id,
            Rating.media_id == self.movie.id,
            Rating.season_number.is_(None),
        ))).scalar_one()
        movie_rating.rated_at = datetime(2026, 1, 1)
        changed = {}
        outcome = await reconcile_cloud_rating(
            self.db,
            provider='mdblist',
            user_id=self.owner.id,
            media=self.movie,
            season_number=None,
            remote_score=7,
            remote_rated_at=datetime(2027, 1, 1),
            existing={(self.movie.id, None): movie_rating},
            changed=changed,
        )
        self.assertEqual(outcome, 'applied')
        self.assertEqual(changed, {(self.movie.id, None): 7})
        movie_entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(movie_entry.manual_score, 7)

        show_response = await self.save(
            self.show,
            rating_mode='average',
            season_scores={'1': 6, '2': 8},
        )
        self.assertEqual(show_response.status_code, 200, show_response.text)
        show_rating = (await self.db.execute(select(Rating).where(
            Rating.user_id == self.owner.id,
            Rating.media_id == self.show.id,
            Rating.season_number.is_(None),
        ))).scalar_one()
        show_rating.rated_at = datetime(2026, 1, 1)
        outcome = await reconcile_cloud_rating(
            self.db,
            provider='mdblist',
            user_id=self.owner.id,
            media=self.show,
            season_number=None,
            remote_score=9,
            remote_rated_at=datetime(2027, 1, 1),
            existing={(self.show.id, None): show_rating},
            changed={},
        )
        self.assertEqual(outcome, 'conflict')
        show_entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.show.id,
        ))).scalar_one()
        self.assertEqual(show_entry.rating_mode, 'average')
        self.assertEqual(show_rating.rating, 7)
        review = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.media_id == self.show.id,
            SyncReview.kind == 'rating_conflict',
        ))).scalar_one()
        resolved = await self.client.post(
            f'/tracking/recent-events/{review.id}',
            json={'action': 'confirm'},
        )
        self.assertEqual(resolved.status_code, 200, resolved.text)
        await self.db.refresh(show_entry)
        self.assertEqual(show_entry.rating_mode, 'manual')
        self.assertEqual(show_entry.manual_score, 9)
        self.assertEqual(show_entry.season_scores, {'1': 6, '2': 8})

    async def test_scheduled_catalogue_refresh_targets_stale_tracked_series_once(self):
        from core.tracking_metadata import refresh_tracked_catalogues

        self.show.tmdb_id = 987654301
        self.show.tmdb_data = {
            'tracking_catalogue_refreshed_at': (
                datetime.now().astimezone() - timedelta(days=2)
            ).isoformat(),
        }
        canonical = Show(
            title='Fixture Show',
            tmdb_id=self.show.tmdb_id,
            canonical_source='tmdb',
            status='Returning Series',
        )
        self.db.add(canonical)
        await self.save(self.show, status='watching')
        # The same shared title tracked by another user must still refresh once.
        self.db.add(TrackedEntry(
            user_id=self.friend.id,
            media_id=self.show.id,
            status='planning',
            rating_mode='manual',
            season_scores={},
            progress=0,
            favorite=False,
            rewatch_count=0,
        ))
        await self.db.commit()

        with patch(
            'core.tracking_metadata.hydrate_tracking_episodes',
            AsyncMock(return_value=12),
        ) as hydrate:
            stats = await refresh_tracked_catalogues(self.db, 'fixture-key')

        hydrate.assert_awaited_once_with(self.db, self.show, 'fixture-key')
        self.assertEqual(stats, {
            'refreshed': 1,
            'episodes': 12,
            'skipped': 0,
            'failed': 0,
        })

    async def test_scheduled_catalogue_refresh_includes_tvdb_native_series(self):
        from core.tracking_metadata import refresh_tracked_catalogues

        self.show.tvdb_id = 7654301
        canonical = Show(
            title='Fixture Show', tvdb_id=self.show.tvdb_id,
            canonical_source='tvdb', status='Continuing',
        )
        self.db.add(canonical)
        await self.save(self.show, status='watching')
        await self.db.commit()

        with patch(
            'core.tracking_metadata.hydrate_tracking_episodes',
            AsyncMock(return_value=8),
        ) as hydrate:
            stats = await refresh_tracked_catalogues(
                self.db, None, tvdb_api_key='tvdb-key',
            )

        hydrate.assert_awaited_once_with(self.db, self.show, None, 'tvdb-key')
        self.assertEqual(stats, {
            'refreshed': 1,
            'episodes': 8,
            'skipped': 0,
            'failed': 0,
        })

    async def test_newer_cloud_watch_completion_updates_existing_entry(self):
        from core.cloud_history_reconciliation import reconcile_cloud_watch_events

        await self.save(self.movie, status='planning')
        self.db.add(CloudBaseline(
            user_id=self.owner.id,
            provider='trakt',
            approved=True,
            snapshot={},
        ))
        watched_at = datetime.now() + timedelta(days=1)
        self.db.add(WatchEvent(
            user_id=self.owner.id,
            media_id=self.movie.id,
            completed=True,
            watched_at=watched_at,
        ))
        await self.db.commit()

        applied_media_ids = set()
        stats = await reconcile_cloud_watch_events(
            self.db,
            user_id=self.owner.id,
            provider='trakt',
            new_media_ids={self.movie.id},
            applied_media_ids=applied_media_ids,
        )

        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(stats['applied'], 1)
        self.assertEqual(applied_media_ids, {self.movie.id})
        self.assertEqual(entry.status, 'completed')
        self.assertEqual(entry.finish_date, watched_at.date())
        notification = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.provider == 'trakt',
            SyncReview.kind == 'cloud_update',
        ))).scalar_one()
        self.assertEqual(notification.state, 'confirmed')
        self.assertEqual(notification.priority, 'low')
        self.assertIn({
            'field': 'finish_date',
            'previous': None,
            'proposed': watched_at.date().isoformat(),
        }, notification.payload['changes'])
        prompt = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.kind == 'rating_needed',
        ))).scalar_one()
        self.assertEqual(prompt.state, 'confirmed')
        self.assertEqual(prompt.payload['push_state'], 'pending')
        activity = (await self.db.execute(select(TrackingActivity).where(
            TrackingActivity.user_id == self.owner.id,
            TrackingActivity.media_id == self.movie.id,
        ))).scalars().all()
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity[0].status, 'completed')
        self.assertTrue(activity[0].payload['status_changed'])

    async def test_next_sync_dismisses_only_unambiguous_legacy_watch_conflicts(self):
        from core.cloud_history_reconciliation import reconcile_cloud_watch_events

        conn = MediaServerConnection(
            user_id=self.owner.id, type='jellyfin', name='Fixture Jellyfin',
            url='https://example.test', token='fixture',
        )
        self.db.add(conn)
        await self.db.flush()
        changes = [{'field': 'status', 'previous': 'dropped', 'proposed': 'completed'}]
        legacy_cloud = SyncReview(
            user_id=self.owner.id, provider='trakt', kind='cloud_conflict',
            state='pending', payload={'changes': changes},
            message='Trakt: imported watch history differs from your local title data, '
                    'but its time cannot be ordered against your local edit. Your local values were kept.',
        )
        legacy_stream = SyncReview(
            user_id=self.owner.id, connection_id=conn.id, provider='jellyfin',
            kind='conflict', state='pending', payload={'changes': changes},
            message='jellyfin: imported watch history differs from your local title data, '
                    'but its time cannot be ordered against your local edit. Your local values were kept.',
        )
        playback_conflict = SyncReview(
            user_id=self.owner.id, connection_id=conn.id, provider='jellyfin',
            kind='conflict', state='pending', payload={},
            message='Playback changed on a connected account.',
        )
        ambiguous_unmatched = SyncReview(
            user_id=self.owner.id, provider='trakt', kind='unmatched_import',
            state='pending', payload={'external_key': 'movies:imdb:tt1234567',
                                      'title': 'Fixture Film', 'media_kind': 'movies'},
            message='Trakt could not match Fixture Film.',
        )
        self.db.add_all([legacy_cloud, legacy_stream, playback_conflict, ambiguous_unmatched])
        await self.db.commit()

        await reconcile_cloud_watch_events(
            self.db, user_id=self.owner.id, provider='trakt', new_media_ids=set(),
        )
        await reconcile_cloud_watch_events(
            self.db, user_id=self.owner.id, provider='jellyfin',
            connection_id=conn.id, new_media_ids=set(),
        )

        for review in (legacy_cloud, legacy_stream):
            await self.db.refresh(review)
            self.assertEqual(review.state, 'corrected')
            self.assertIsNotNone(review.dismissed_at)
        await self.db.refresh(playback_conflict)
        await self.db.refresh(ambiguous_unmatched)
        self.assertEqual(playback_conflict.state, 'pending')
        self.assertIsNone(playback_conflict.dismissed_at)
        self.assertEqual(ambiguous_unmatched.state, 'pending')
        self.assertIsNone(ambiguous_unmatched.dismissed_at)

    async def test_unordered_cloud_watch_preserves_local_status_without_conflict_notification(self):
        from core.cloud_history_reconciliation import reconcile_cloud_watch_events
        from core.cloud_reconciliation import cloud_push_is_approved

        await self.save(self.movie, status='dropped')
        self.db.add(CloudBaseline(
            user_id=self.owner.id,
            provider='simkl',
            approved=True,
            snapshot={},
        ))
        self.db.add(WatchEvent(
            user_id=self.owner.id,
            media_id=self.movie.id,
            completed=True,
            watched_at=None,
        ))
        await self.db.commit()

        applied_media_ids = set()
        stats = await reconcile_cloud_watch_events(
            self.db,
            user_id=self.owner.id,
            provider='simkl',
            new_media_ids={self.movie.id},
            applied_media_ids=applied_media_ids,
        )

        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.provider == 'simkl',
            SyncReview.kind == 'cloud_conflict',
        ))).scalars().all()
        self.assertEqual(stats['conflicts'], 1)
        self.assertEqual(applied_media_ids, set())
        self.assertEqual(entry.status, 'dropped')
        self.assertEqual(reviews, [])
        self.assertTrue(await cloud_push_is_approved(self.db, self.owner.id, 'simkl'))

    async def test_first_cloud_import_preserves_ambiguous_history_without_conflict_notification(self):
        from core.cloud_history_reconciliation import reconcile_cloud_watch_events

        await self.save(self.movie, status='dropped', progress=1)
        self.db.add(WatchEvent(
            user_id=self.owner.id,
            media_id=self.movie.id,
            completed=True,
            watched_at=None,
        ))
        await self.db.commit()

        stats = await reconcile_cloud_watch_events(
            self.db,
            user_id=self.owner.id,
            provider='trakt',
            new_media_ids={self.movie.id},
        )

        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.provider == 'trakt',
            SyncReview.kind == 'cloud_conflict',
        ))).scalars().all()
        self.assertEqual(stats['conflicts'], 1)
        self.assertEqual(entry.status, 'dropped')
        self.assertEqual(entry.progress, 0)
        self.assertEqual(reviews, [])

    async def test_cloud_history_resolution_applies_reviewed_fields_together(self):
        await self.save(self.movie, status='paused', progress=1)
        review = SyncReview(
            user_id=self.owner.id,
            media_id=self.movie.id,
            provider='simkl',
            kind='cloud_conflict',
            previous_status='paused',
            proposed_status='completed',
            message='Fixture field conflict',
            payload={'changes': [
                {'field': 'status', 'previous': 'paused', 'proposed': 'completed'},
                {'field': 'finish_date', 'previous': None, 'proposed': '2026-09-18'},
                {'field': 'progress', 'previous': 1, 'proposed': 8},
            ]},
        )
        self.db.add(review)
        await self.db.commit()

        response = await self.client.post(
            f'/tracking/recent-events/{review.id}',
            json={'action': 'confirm'},
        )

        self.assertEqual(response.status_code, 200, response.text)
        await self.db.refresh(review)
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(review.state, 'confirmed')
        self.assertEqual(entry.status, 'completed')
        self.assertEqual(entry.finish_date, date(2026, 9, 18))
        self.assertEqual(entry.progress, 1)

    async def test_title_omits_instance_community_average(self):
        await self.save(self.movie, status='completed', manual_score=8)
        self.db.add(TrackedEntry(
            user_id=self.friend.id,
            media_id=self.movie.id,
            status='completed',
            manual_score=10,
        ))
        await self.db.commit()

        res = await self.client.get(f'/tracking/title/{self.movie.id}')
        self.assertEqual(res.status_code, 200, res.text)
        self.assertNotIn('community_average', res.json())
        self.assertNotIn('community_count', res.json())

        friend_profile = (await self.db.execute(
            select(UserProfileData).where(UserProfileData.user_id == self.friend.id)
        )).scalar_one()
        friend_profile.privacy_level = PrivacyLevel.public
        await self.db.commit()
        res = await self.client.get(f'/tracking/title/{self.movie.id}')
        self.assertNotIn('community_average', res.json())

    async def test_release_preferences_default_and_patch(self):
        initial=await self.client.get('/tracking/preferences')
        self.assertEqual(initial.status_code,200,initial.text)
        expected={
            'include_rereleases':False,
            'auto_confirm':False,'combine_lists':True,
            'show_list_counts':False,
            'watch_state_sync':'conservative',
            'show_movies_series':True,'show_games':True,'show_game_achievements':True,'hide_erotic_games':True,
            'default_sort':'title',
            'low_priority_notifications':True,'low_priority_retention_days':7,
            'show_new_ratings_popup':True,
            'new_season_release_dates':True,'new_season_releases':True,
            'remove_specials_seasons':True,
        }
        self.assertEqual({key:initial.json()[key] for key in expected},expected)
        changed=await self.client.patch('/tracking/preferences',json={
            'combine_lists':False,'default_sort':'updated','low_priority_notifications':False,
            'low_priority_retention_days':14,'show_new_ratings_popup':False,
            'new_season_release_dates':False,'new_season_releases':False,
        })
        self.assertEqual(changed.status_code,200,changed.text)
        self.assertFalse(changed.json()['combine_lists'])
        self.assertEqual(changed.json()['default_sort'],'updated')
        self.assertEqual(changed.json()['low_priority_retention_days'],14)
        self.assertFalse(changed.json()['show_new_ratings_popup'])
        self.assertFalse(changed.json()['new_season_release_dates'])
        self.assertFalse(changed.json()['new_season_releases'])
        invalid=await self.client.patch('/tracking/preferences',json={'default_sort':'random'})
        self.assertEqual(invalid.status_code,422,invalid.text)

    async def test_list_counts_are_private_and_survive_unrelated_changes(self):
        self.assertFalse((await self.client.get('/tracking/preferences')).json()['show_list_counts'])
        enabled = await self.client.patch('/tracking/preferences', json={'show_list_counts': True})
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(enabled.json()['show_list_counts'])
        unrelated = await self.client.patch('/tracking/preferences', json={'default_sort': 'score'})
        self.assertTrue(unrelated.json()['show_list_counts'])
        self.viewer = self.friend
        self.assertFalse((await self.client.get('/tracking/preferences')).json()['show_list_counts'])
        self.viewer = self.owner
        self.assertTrue((await self.client.get('/tracking/preferences')).json()['show_list_counts'])
        invalid = await self.client.patch('/tracking/preferences', json={'show_list_counts': None})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        disabled = await self.client.patch('/tracking/preferences', json={'show_list_counts': False})
        self.assertFalse(disabled.json()['show_list_counts'])

    async def test_specials_visibility_is_saved_per_viewer_and_survives_unrelated_changes(self):
        disabled = await self.client.patch('/tracking/preferences', json={'remove_specials_seasons': False})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()['remove_specials_seasons'])
        changed = await self.client.patch('/tracking/preferences', json={'default_sort': 'score'})
        self.assertFalse(changed.json()['remove_specials_seasons'])
        self.viewer = self.friend
        other = await self.client.get('/tracking/preferences')
        self.assertTrue(other.json()['remove_specials_seasons'])
        self.viewer = self.owner
        saved = await self.client.get('/tracking/preferences')
        self.assertFalse(saved.json()['remove_specials_seasons'])
        invalid = await self.client.patch('/tracking/preferences', json={'remove_specials_seasons': None})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        enabled = await self.client.patch('/tracking/preferences', json={'remove_specials_seasons': True})
        self.assertTrue(enabled.json()['remove_specials_seasons'])

    async def test_watch_state_sync_defaults_for_existing_accounts_and_is_private(self):
        initial = await self.client.get('/tracking/preferences')
        self.assertEqual(initial.json()['watch_state_sync'], 'conservative')
        changed = await self.client.patch('/tracking/preferences', json={'watch_state_sync': 'immediate'})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()['watch_state_sync'], 'immediate')
        unrelated = await self.client.patch('/tracking/preferences', json={'default_sort': 'score'})
        self.assertEqual(unrelated.json()['watch_state_sync'], 'immediate')
        self.viewer = self.friend
        self.assertEqual((await self.client.get('/tracking/preferences')).json()['watch_state_sync'], 'conservative')
        self.viewer = self.owner
        for value in (None, 'reserved', True):
            invalid = await self.client.patch('/tracking/preferences', json={'watch_state_sync': value})
            self.assertEqual(invalid.status_code, 422, invalid.text)
        changed = await self.client.patch('/tracking/preferences', json={'watch_state_sync': 'conservative'})
        self.assertEqual(changed.json()['watch_state_sync'], 'conservative')

    async def test_profile_partial_patch_and_markdown_bio_limit(self):
        changed = await self.client.patch('/profile/me', json={'country': 'DE'})
        self.assertEqual(changed.status_code, 200, changed.text)
        bio = '# Hello\n\n**Movies** and *series*'
        saved = await self.client.patch('/profile/me', json={'bio': bio})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()['country'], 'DE')
        self.assertEqual(saved.json()['bio'], bio)
        boundary = await self.client.patch('/profile/me', json={'bio': 'x' * 5000})
        self.assertEqual(boundary.status_code, 200, boundary.text)
        rejected = await self.client.patch('/profile/me', json={'bio': 'x' * 5001})
        self.assertEqual(rejected.status_code, 422, rejected.text)
        current = await self.client.get('/profile/me')
        self.assertEqual(current.json()['bio'], 'x' * 5000)
        removed = await self.client.patch('/profile/me', json={'bio': None})
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertIsNone(removed.json()['bio'])

    async def test_profile_color_is_public_and_site_preference_is_private(self):
        default = await self.client.get('/profile/me')
        self.assertEqual(default.json()['profile_color'], '#3db4f2')
        self.assertFalse(default.json()['apply_site_wide'])

        changed = await self.client.patch('/profile/me', json={
            'profile_color': '#C063FF', 'apply_site_wide': True,
        })
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()['profile_color'], '#c063ff')
        self.assertTrue(changed.json()['apply_site_wide'])
        invalid = await self.client.patch('/profile/me', json={'profile_color': 'rgb(192, 99, 255)'})
        self.assertEqual(invalid.status_code, 422, invalid.text)

        self.viewer = self.friend
        public = await self.client.get(f'/profile/{self.owner.id}')
        self.assertEqual(public.status_code, 200, public.text)
        self.assertEqual(public.json()['profile_color'], '#c063ff')
        self.assertNotIn('apply_site_wide', public.json())
        tracking = await self.client.get(f'/tracking/people/{self.owner.username}')
        self.assertEqual(tracking.json()['profile_color'], '#c063ff')
        self.assertNotIn('apply_site_wide', tracking.json())

        own = await self.client.get('/profile/me')
        self.assertEqual(own.json()['profile_color'], '#3db4f2')
        self.assertFalse(own.json()['apply_site_wide'])
        saved_owner = await self.db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.owner.id))
        self.assertEqual(saved_owner.profile_color, '#c063ff')

    async def test_profile_color_defaults_when_profile_row_is_missing(self):
        profile = await self.db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.owner.id))
        await self.db.delete(profile)
        await self.db.commit()
        own = await self.client.get('/profile/me')
        self.assertEqual(own.json()['profile_color'], '#3db4f2')
        self.assertFalse(own.json()['apply_site_wide'])
        created = await self.client.patch('/profile/me', json={'profile_color': '#4cca51'})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()['profile_color'], '#4cca51')
        self.assertFalse(created.json()['apply_site_wide'])

    async def test_resolved_low_priority_notification_disappears_after_seen(self):
        review=SyncReview(user_id=self.owner.id,media_id=self.movie.id,kind='playback_removed',state='confirmed',message='Applied automatically')
        self.db.add(review);await self.db.commit()
        recent=await self.client.get('/tracking/recent-events')
        self.assertEqual([row['id'] for row in recent.json()['results']],[review.id])
        seen=await self.client.post('/tracking/recent-events/seen',json={'ids':[review.id]})
        self.assertEqual(seen.status_code,200,seen.text)
        recent=await self.client.get('/tracking/recent-events')
        self.assertEqual(recent.json()['results'],[])

    async def test_repeated_connection_failure_has_one_alert_until_success(self):
        connection=MediaServerConnection(user_id=self.owner.id,type='jellyfin',name='Living Room',url='https://example.test',token='fixture')
        self.db.add(connection);await self.db.flush()
        self.db.add(SyncJob(user_id=self.owner.id,source=CollectionSource.jellyfin,
            connection_id=connection.id,status=SyncStatus.failed,error_message='Timed out'))
        await self.db.commit()
        first=(await self.client.get('/tracking/recent-events')).json()
        self.assertEqual(first['pending'],0)
        self.assertEqual(first['results'],[])

        self.db.add(SyncJob(user_id=self.owner.id,source=CollectionSource.jellyfin,
            connection_id=connection.id,status=SyncStatus.failed,error_message='Timed out again'))
        await self.db.commit()
        repeated=(await self.client.get('/tracking/recent-events')).json()
        self.assertEqual(repeated['pending'],1)
        self.assertEqual(len(repeated['results']),1)
        self.assertEqual(repeated['results'][0]['kind'],'connection_failure')
        self.assertEqual(repeated['results'][0]['payload']['title'],'Living Room')
        self.assertEqual(repeated['results'][0]['payload']['reason'],'repeated_failure')
        self.assertEqual(repeated['results'][0]['payload']['resolve_url'],f'/connections#conn-body-{connection.id}')

        self.db.add(SyncJob(user_id=self.owner.id,source=CollectionSource.jellyfin,
            connection_id=connection.id,status=SyncStatus.completed))
        await self.db.commit()
        recovered=(await self.client.get('/tracking/recent-events')).json()
        self.assertEqual(recovered['pending'],0)
        self.assertEqual(recovered['results'],[])

    async def test_authentication_failure_alerts_immediately_for_cloud_provider(self):
        self.db.add(SyncJob(user_id=self.owner.id,source=CollectionSource.trakt,
            status=SyncStatus.failed,error_message='401 Unauthorized'))
        await self.db.commit()
        payload=(await self.client.get('/tracking/recent-events')).json()
        self.assertEqual(payload['pending'],1)
        self.assertEqual(len(payload['results']),1)
        alert=payload['results'][0]
        self.assertEqual(alert['provider'],'trakt')
        self.assertEqual(alert['payload']['reason'],'authorization')
        self.assertEqual(alert['payload']['resolve_url'],'/connections#trakt-body')

    async def test_local_delivery_state_stays_out_of_provider_review_inbox(self):
        self.db.add(TrackingDeletion(user_id=self.owner.id,media_id=self.movie.id,pending_connections=['trakt']))
        review=SyncReview(
            user_id=self.owner.id,
            media_id=self.movie.id,
            kind='outbound_pending',
            state='pending',
            message='Local tracking data was deleted.',
        )
        self.db.add(review);await self.db.commit()

        recent=await self.client.get('/tracking/recent-events')
        self.assertEqual(recent.status_code,200,recent.text)
        payload=recent.json()
        self.assertEqual(payload['pending'],0)
        self.assertEqual(payload['results'],[])
        self.assertEqual(len(payload['outbound']),1)
        self.assertEqual(payload['outbound'][0]['title'],self.movie.title)
        self.assertEqual(payload['outbound'][0]['deliveries'][0]['connection'],'Trakt')

    async def test_connection_delivery_groups_by_title_until_every_service_finishes(self):
        stremio=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Stremio',url='https://example.test',token='fixture')
        nuvio=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Nuvio',url='https://example.test',token='fixture')
        self.db.add_all([stremio,nuvio]);await self.db.flush()
        marker=TrackingDeletion(user_id=self.owner.id,media_id=self.movie.id,
            pending_connections=[f'connection:{stremio.id}',f'connection:{nuvio.id}','trakt'])
        review=SyncReview(user_id=self.owner.id,media_id=self.movie.id,kind='outbound_pending',state='pending',message='Pending resets')
        stream_a=StreamAction(user_id=self.owner.id,connection_id=stremio.id,media_id=self.movie.id,action='reset',payload={},state='pending')
        stream_b=StreamAction(user_id=self.owner.id,connection_id=nuvio.id,media_id=self.movie.id,action='reset',payload={},state='pending')
        cloud=CloudAction(user_id=self.owner.id,provider='trakt',media_id=self.movie.id,action='reset',payload={},state='pending')
        self.db.add_all([marker,review,stream_a,stream_b,cloud]);await self.db.commit()

        initial=(await self.client.get('/tracking/recent-events')).json()['outbound']
        self.assertEqual(len(initial),1)
        self.assertEqual({item['connection'] for item in initial[0]['deliveries']},{'Stremio','Nuvio','Trakt'})

        stream_a.state='applied';stream_b.last_error='TimeoutError'
        marker.pending_connections=[f'connection:{nuvio.id}','trakt']
        await self.db.commit()
        partial=(await self.client.get('/tracking/recent-events')).json()['outbound']
        self.assertEqual(len(partial),1)
        self.assertEqual({item['connection'] for item in partial[0]['deliveries']},{'Nuvio','Trakt'})
        self.assertEqual(next(item for item in partial[0]['deliveries'] if item['connection']=='Nuvio')['error'],'TimeoutError')

        cloud.state='applied';stream_b.attempts=2;stream_b.last_error=None
        marker.pending_connections=[f'connection:{nuvio.id}']
        await self.db.commit()
        retry=(await self.client.get('/tracking/recent-events')).json()['outbound']
        self.assertEqual(len(retry),1)
        self.assertEqual([item['connection'] for item in retry[0]['deliveries']],['Nuvio'])

        stream_b.state='applied';marker.pending_connections=[];review.state='confirmed'
        await self.db.commit()
        self.assertEqual((await self.client.get('/tracking/recent-events')).json()['outbound'],[])

    async def test_nuvio_resume_reviews_offer_two_choices_and_can_auto_approve(self):
        from core.stream_actions import dispatch_stream_actions, check_nuvio_resume

        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Nuvio profile 2',
            url='https://example.test', token='fixture', server_user_id='2', push_playback=True)
        self.db.add_all([conn, TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='watching')])
        await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True, snapshot={}))
        remote = {'content_id': 'tt1000', 'progress_key': 'tt1000', 'position': 20_000, 'duration': 100_000,
                  'last_watched': 1760000000000}
        incoming = {**remote, 'content_type': 'movie', 'position': 40_000, 'observed_at': '2026-11-08T22:54:59Z'}

        async def push(_db, _conn, record, *, verified, auto_approve):
            check_nuvio_resume(record, remote, verified, auto_approve)

        with patch('core.stream_actions.push_nuvio_progress', side_effect=push):
            for choice, state in (('keep', 'cancelled'), ('confirm', 'pending'), ('preference', 'pending')):
                action = StreamAction(user_id=self.owner.id, media_id=self.movie.id, connection_id=conn.id,
                    action='upsert', payload=incoming)
                self.db.add(action)
                await self.db.commit()
                await dispatch_stream_actions(self.db, self.owner.id)
                self.assertEqual(action.state, 'conflict')
                inbox = (await self.client.get('/tracking/recent-events')).json()
                self.assertEqual(inbox['outbound'], [])
                review, = [row for row in inbox['results'] if row['kind'] == 'resume_conflict']
                self.assertEqual(review['payload']['incoming']['position'], 40_000)
                self.assertEqual(review['payload']['remote']['position'], 20_000)
                self.assertTrue(review['payload']['remote']['last_watched'].endswith('Z'))
                if choice == 'preference':
                    response = await self.client.patch('/tracking/preferences', json={'auto_approve_uncertain_resume': True})
                    self.assertTrue(response.json()['auto_approve_uncertain_resume'])
                else:
                    response = await self.client.post(f"/tracking/recent-events/{review['id']}", json={'action': choice})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(action.state, state)
                if state == 'pending':
                    await dispatch_stream_actions(self.db, self.owner.id)
                    self.assertEqual(action.state, 'applied')
                self.assertEqual((await self.client.get('/tracking/recent-events')).json()['results'], [])

            future = StreamAction(user_id=self.owner.id, media_id=self.movie.id, connection_id=conn.id,
                action='upsert', payload=incoming)
            self.db.add(future)
            await self.db.commit()
            await dispatch_stream_actions(self.db, self.owner.id)
            self.assertEqual(future.state, 'applied')

    async def test_favorite_only_patch_does_not_dispatch_provider_work(self):
        response = await self.save(self.movie, favorite=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['favorite'])
        self.local_outbound.assert_not_awaited()
        first_job_id = response.json()['delivery_job_id']
        jobs_before = len((await self.db.execute(select(TrackingDeliveryJob).where(
            TrackingDeliveryJob.user_id == self.owner.id,
            TrackingDeliveryJob.media_id == self.movie.id,
        ))).scalars().all())

        repeated = await self.save(self.movie, favorite=True)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertTrue(repeated.json()['favorite'])
        self.assertEqual(repeated.json()['delivery_job_id'], first_job_id)
        jobs_after = len((await self.db.execute(select(TrackingDeliveryJob).where(
            TrackingDeliveryJob.user_id == self.owner.id,
            TrackingDeliveryJob.media_id == self.movie.id,
        ))).scalars().all())
        self.assertEqual(jobs_after, jobs_before)
        self.local_outbound.assert_not_awaited()

    async def test_unlisted_favorite_preserves_absent_status_and_survives_list_addition(self):
        from models.tracking import MediaFavorite
        response = await self.save(self.movie, favorite=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['status'])
        self.assertIsNone(await self.db.scalar(select(TrackedEntry).where(TrackedEntry.user_id == self.owner.id, TrackedEntry.media_id == self.movie.id)))
        self.assertIsNotNone(await self.db.get(MediaFavorite, (self.owner.id, self.movie.id)))
        editor = (await self.client.get(f'/tracking/editor/{self.movie.id}')).json()
        self.assertTrue(editor['favorite']); self.assertIsNone(editor['entry'])
        profile = (await self.client.get(f'/tracking/people/{self.owner.username}')).json()
        self.assertEqual(profile['counts']['movies'], 0)
        self.assertEqual(profile['counts']['favorites'], 1)
        self.assertEqual(profile['favorites'][0]['id'], self.movie.id)
        self.local_outbound.assert_not_awaited()
        listed = await self.save(self.movie, status='paused')
        self.assertTrue(listed.json()['favorite'])
        unfavorite = await self.save(self.movie, favorite=False)
        self.assertEqual(unfavorite.json()['status'], 'paused')
        self.assertFalse(unfavorite.json()['favorite'])

    async def test_independent_favorite_survives_rating_created_entry_in_all_projections(self):
        self.assertEqual((await self.save(self.movie,favorite=True)).status_code,200)
        rated=await self.client.post('/ratings',json={'media_id':self.movie.id,'media_type':'movie','rating':8})
        self.assertEqual(rated.status_code,200,rated.text)
        entry=await self.db.scalar(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))
        self.assertFalse(entry.favorite)
        for viewer in (self.owner,self.friend):
            self.viewer=viewer
            for kind in ('movie','all'):
                response=await self.client.get(f'/tracking/profile/{self.owner.username}/{kind}')
                self.assertEqual(response.status_code,200,response.text)
                listed=next(row for row in response.json()['entries'] if row['id']==self.movie.id)
                self.assertTrue(listed['favorite'])
        self.viewer=self.owner
        details=(await self.client.get(f'/tracking/title/{self.movie.id}')).json()
        self.assertTrue(details['favorite']);self.assertTrue(details['entry']['favorite'])
        self.assertTrue((await self.save(self.movie,notes='Local edit')).json()['favorite'])
        self.assertFalse((await self.save(self.movie,favorite=False,notes='Unfavorite')).json()['favorite'])
        listed=(await self.client.get(f'/tracking/profile/{self.owner.username}/movie')).json()['entries']
        self.assertFalse(next(row for row in listed if row['id']==self.movie.id)['favorite'])

    async def test_favorites_preserve_every_existing_status_and_tracking_history(self):
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='planning',
            progress=1, manual_score=8, rating_mode='manual', season_scores={},
            start_date=date(2024, 1, 1), finish_date=date(2024, 2, 1))
        self.db.add(entry); await self.db.commit()
        for status in ('planning', 'watching', 'completed', 'paused', 'dropped'):
            entry.status = status; await self.db.commit()
            for favorite in (True, False):
                saved = await self.save(self.movie, favorite=favorite)
                self.assertEqual(saved.status_code, 200, saved.text)
                result = saved.json()
                self.assertEqual(result['status'], status)
                self.assertEqual(result['progress'], 1)
                self.assertEqual(result['score'], 8)
                self.assertEqual(result['start_date'], '2024-01-01')
                self.assertEqual(result['finish_date'], '2024-02-01')
        self.assertIsNone(await self.db.scalar(select(TrackingActivity.id).where(TrackingActivity.user_id == self.owner.id)))
        self.assertIsNone(await self.db.scalar(select(TrackingDeliveryJob.id).where(TrackingDeliveryJob.user_id == self.owner.id)))
        self.local_outbound.assert_not_awaited()

    async def test_library_action_saves_without_a_connection_and_survives_refresh(self):
        response=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':True})
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()['desired'])
        self.assertFalse(response.json()['pending'])
        self.assertTrue((await self.client.get(f'/tracking/library/{self.movie.id}')).json()['desired'])
        self.assertEqual([row['id'] for row in (await self.client.get('/tracking/library')).json()['results']],
                         [self.movie.id])
        self.assertIsNotNone((await self.db.execute(select(StreamingLibraryIntent).where(
            StreamingLibraryIntent.user_id==self.owner.id,
            StreamingLibraryIntent.media_id==self.movie.id))).scalar_one_or_none())
        removed=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':False})
        self.assertEqual(removed.status_code,200,removed.text)
        self.assertEqual((await self.client.get('/tracking/library')).json()['results'],[])

    async def test_library_action_waits_for_first_connection_review(self):
        from core import stremio
        self.movie.tmdb_data={'external_ids':{'imdb_id':'tt1234567'}}
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Stremio',
            url='https://example.test',token='fixture',push_collection=True)
        self.db.add(conn);await self.db.commit()
        with patch.object(stremio,'datastore_put',AsyncMock()) as write:
            response=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':True})
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()['pending'])
        state=(await self.client.get(f'/tracking/library/{self.movie.id}')).json()
        self.assertIn('Run a full import',state['connections'][0]['error'])
        write.assert_not_awaited()
        self.assertEqual((await self.client.get('/tracking/recent-events')).json()['outbound'][0]['title'],self.movie.title)

    async def test_disabled_library_push_is_not_a_pending_connection_update(self):
        connection = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Read-only Stremio',
            url='https://example.test', token='fixture', push_collection=False)
        self.db.add(connection)
        await self.db.flush()
        intent = StreamingLibraryIntent(user_id=self.owner.id, media_id=self.movie.id, desired=True)
        self.db.add(intent)
        await self.db.flush()
        self.db.add(StreamingLibraryDelivery(intent_id=intent.id, connection_id=connection.id,
            desired=True, state='pending', attempts=1, last_error='StremioAPIError'))
        await self.db.commit()

        payload = (await self.client.get('/tracking/recent-events')).json()
        self.assertEqual(payload['outbound'], [])

    async def test_later_connection_receives_saved_library_choice_after_review(self):
        from core.streaming_library import retry_pending_library_deliveries
        from core import stremio

        self.movie.tmdb_data={'external_ids':{'imdb_id':'tt1234567'}}
        saved=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':True})
        self.assertEqual(saved.status_code,200,saved.text)
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Later Stremio',
            url='https://example.test',token='fixture',push_collection=True)
        self.db.add(conn);await self.db.flush()
        self.db.add(StreamBaseline(connection_id=conn.id,user_id=self.owner.id,snapshot={},approved=True))
        await self.db.commit()
        with (patch.object(stremio,'datastore_get',AsyncMock(return_value=[])),
              patch.object(stremio,'datastore_put',AsyncMock()) as write):
            await retry_pending_library_deliveries(self.db,self.owner.id,conn.id)
        write.assert_awaited_once()
        self.assertEqual((await self.client.get(f'/tracking/library/{self.movie.id}')).json()['connections'][0]['state'],'applied')

    async def test_pending_library_delivery_retries_without_another_provider_pull(self):
        from core import stremio

        self.movie.tmdb_data={'external_ids':{'imdb_id':'tt987650031'}}
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Retry Stremio',
            url='https://example.test',token='fixture',push_collection=True)
        self.db.add(conn);await self.db.flush()
        self.db.add(StreamBaseline(connection_id=conn.id,user_id=self.owner.id,snapshot={},approved=True))
        await self.db.commit()

        with (patch.object(stremio,'datastore_get',AsyncMock(return_value=[])),
              patch.object(stremio,'datastore_put',AsyncMock(side_effect=[RuntimeError('offline'), None])) as write):
            saved=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':True})
            self.assertEqual(saved.status_code,200,saved.text)
            self.assertTrue(saved.json()['pending'])
            delivery=(await self.db.execute(select(StreamingLibraryDelivery).where(
                StreamingLibraryDelivery.connection_id==conn.id))).scalar_one()
            self.assertEqual((delivery.state,delivery.attempts,delivery.last_error),
                ('pending',1,'RuntimeError'))

            request_db = self.db
            class _Context:
                async def __aenter__(self): return request_db
                async def __aexit__(self,*_args): return False
            await scheduler._dispatch_pending_stream_actions_once(lambda: _Context())

        await self.db.refresh(delivery)
        self.assertEqual((delivery.state,delivery.attempts,delivery.last_error),('applied',2,None))
        self.assertEqual(write.await_count,2)

    async def test_provider_clear_keeps_pending_library_delivery_dormant_until_new_choice(self):
        from core.streaming_library import (
            clear_pending_library_deliveries,
            dispatch_pending_library_deliveries,
            retry_pending_library_deliveries,
            set_library_intent,
        )
        from core import stremio

        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Cleared Stremio',
            url='https://example.test',token='fixture',push_collection=True)
        self.db.add(conn);await self.db.flush()
        intent=StreamingLibraryIntent(user_id=self.owner.id,media_id=self.movie.id,desired=True)
        self.db.add(intent);await self.db.flush()
        delivery=StreamingLibraryDelivery(intent_id=intent.id,connection_id=conn.id,desired=True,
            state='pending',attempts=2,last_error='StremioAPIError')
        self.db.add(delivery);await self.db.commit()
        missing_intent = StreamingLibraryIntent(user_id=self.owner.id, media_id=self.show.id, desired=True)
        self.db.add(missing_intent);await self.db.commit()

        self.assertEqual(await clear_pending_library_deliveries(self.db,self.owner.id,conn.id),2)
        await self.db.commit()
        with patch.object(stremio,'datastore_put',AsyncMock()) as write:
            await retry_pending_library_deliveries(self.db,self.owner.id,conn.id)
            self.assertEqual(await dispatch_pending_library_deliveries(self.db,self.owner.id),0)
        await self.db.refresh(delivery)
        self.assertEqual((delivery.state,delivery.attempts,delivery.last_error),('cleared',2,None))
        missing_delivery = (await self.db.execute(select(StreamingLibraryDelivery).where(
            StreamingLibraryDelivery.intent_id == missing_intent.id,
            StreamingLibraryDelivery.connection_id == conn.id,
        ))).scalar_one()
        self.assertEqual(missing_delivery.state, 'cleared')
        write.assert_not_awaited()

        # A fresh AnyList choice is allowed to reactivate the suppressed row,
        # even when it confirms the current canonical value.
        await set_library_intent(self.db,self.owner.id,self.movie.id,True)
        await self.db.refresh(delivery)
        self.assertEqual(delivery.state,'pending')

    async def test_library_action_tracks_partial_delivery_and_prevents_readding_removed_title(self):
        from core import stremio, nuvio

        self.movie.tmdb_data={'external_ids':{'imdb_id':'tt1234567'}}
        stremio_conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Stremio',
            url='https://example.test',token='fixture',push_collection=True)
        nuvio_conn=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Nuvio',
            url='https://example.test',token='fixture',server_user_id='1',push_collection=True)
        self.db.add_all([stremio_conn,nuvio_conn]);await self.db.flush()
        self.db.add_all([
            StreamBaseline(connection_id=stremio_conn.id,user_id=self.owner.id,snapshot={},approved=True),
            StreamBaseline(connection_id=nuvio_conn.id,user_id=self.owner.id,snapshot={},approved=True),
        ]);await self.db.commit()

        remote={'_id':'tt1234567','name':self.movie.title,'type':'movie','removed':False,
            'temp':False,'_ctime':'2026-01-01T00:00:00Z','_mtime':'2026-01-01T00:00:00Z',
            'state':{'timesWatched':1,'custom':'preserve'}}
        original_commit = self.db.commit
        commit_count = 0
        async def counted_commit():
            nonlocal commit_count
            commit_count += 1
            await original_commit()
        async def fail_nuvio(*args, **kwargs):
            self.assertEqual(commit_count, 1, 'user intent lock must remain held across provider fanout')
            raise RuntimeError('provider unavailable')
        with (patch.object(self.db, 'commit', counted_commit),
              patch.object(stremio,'datastore_get',AsyncMock(return_value=[])),
              patch.object(stremio,'datastore_put',AsyncMock()) as stremio_put,
              patch.object(nuvio,'merge_library',AsyncMock(side_effect=fail_nuvio))):
            added=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':True})
        self.assertEqual(commit_count, 2, 'one intent commit plus one fanout commit')
        self.assertEqual(added.status_code,200,added.text)
        self.assertTrue(added.json()['desired'])
        self.assertTrue(added.json()['pending'])
        state=(await self.client.get(f'/tracking/library/{self.movie.id}')).json()
        self.assertEqual({row['name']:row['state'] for row in state['connections']},
            {'Stremio':'applied','Nuvio':'pending'})
        self.assertEqual(next(row for row in state['connections'] if row['name']=='Nuvio')['error'],'RuntimeError')
        self.assertFalse(stremio_put.await_args.args[1][0]['removed'])
        # Repeating the same desired value must leave the failed delivery
        # pending for explicit retry without starting another provider call.
        with patch.object(nuvio,'merge_library',AsyncMock()) as duplicate_call:
            repeated=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':True})
        self.assertEqual(repeated.status_code,200,repeated.text)
        self.assertTrue(repeated.json()['pending'])
        duplicate_call.assert_not_awaited()
        grouped=(await self.client.get('/tracking/recent-events')).json()['outbound']
        self.assertEqual(len(grouped),1)
        self.assertEqual([row['connection'] for row in grouped[0]['deliveries']],['Nuvio · Library'])

        with patch.object(nuvio,'merge_library',AsyncMock()) as nuvio_merge:
            retried=await self.client.post(f'/tracking/library/{self.movie.id}/retry')
        self.assertEqual(retried.status_code,200,retried.text)
        self.assertFalse(retried.json()['pending'])
        self.assertEqual({row['state'] for row in retried.json()['connections']},{'applied'})
        self.assertEqual(nuvio_merge.await_args.kwargs['additions'][0]['content_id'],'tt1234567')
        self.assertEqual((await self.client.get('/tracking/recent-events')).json()['outbound'],[])
        collection=(await self.db.execute(select(Collection).where(Collection.user_id==self.owner.id,
            Collection.media_id==self.movie.id))).scalar_one()
        self.db.add(CollectionFile(collection_id=collection.id,source=CollectionSource.plex,
            source_id='plex-fixture'))
        await self.db.commit()

        with (patch.object(stremio,'datastore_get',AsyncMock(return_value=[remote])),
              patch.object(stremio,'datastore_put',AsyncMock()) as stremio_remove,
              patch.object(nuvio,'merge_library',AsyncMock()) as nuvio_remove):
            removed=await self.client.put(f'/tracking/library/{self.movie.id}',json={'in_library':False})
        self.assertEqual(removed.status_code,200,removed.text)
        self.assertFalse(removed.json()['desired'])
        self.assertFalse((await self.client.get(f'/tracking/library/{self.movie.id}')).json()['pending'])
        self.assertTrue(stremio_remove.await_args.args[1][0]['removed'])
        self.assertEqual(stremio_remove.await_args.args[1][0]['state']['custom'],'preserve')
        self.assertEqual(nuvio_remove.await_args.kwargs['removed_content_ids'],{'tt1234567'})
        self.assertEqual([item['content_id'] for item in await nuvio_projection.build_library_items(
            self.db,self.owner.id)],[])
        sources=(await self.db.execute(select(CollectionFile.source).join(Collection,
            Collection.id==CollectionFile.collection_id).where(Collection.user_id==self.owner.id,
            Collection.media_id==self.movie.id))).scalars().all()
        self.assertEqual(sources,[CollectionSource.plex])
        self.assertIsNotNone((await self.db.execute(select(StreamingLibraryDelivery).where(
            StreamingLibraryDelivery.connection_id==nuvio_conn.id))).scalar_one_or_none())

    async def test_unmatched_provider_item_can_be_matched_or_ignored(self):
        from core.provider_matching import record_unmatched_import, provider_override
        from core.cloud_reconciliation import require_cloud_reconciliation

        entry={'movie':{'title':'Provider Film','ids':{'imdb':'tt1234567'}}}
        self.db.add(CloudBaseline(user_id=self.owner.id,provider='mdblist',approved=True,snapshot={}))
        self.assertTrue(await record_unmatched_import(
            self.db,user_id=self.owner.id,provider='mdblist',kind='movies',entry=entry
        ))
        await self.db.commit()
        review=(await self.db.execute(select(SyncReview).where(
            SyncReview.user_id==self.owner.id,SyncReview.kind=='unmatched_import'
        ))).scalar_one()
        with self.assertRaises(Exception):
            await require_cloud_reconciliation(self.db,self.owner.id,'mdblist')
        matched=await self.client.post(f'/tracking/recent-events/{review.id}',json={
            'action':'match','media_id':self.movie.id,
        })
        self.assertEqual(matched.status_code,200,matched.text)
        media,ignored,external_key,_=await provider_override(
            self.db,user_id=self.owner.id,provider='mdblist',kind='movies',entry=entry
        )
        self.assertEqual(media.id,self.movie.id);self.assertFalse(ignored)
        self.assertTrue(external_key.startswith('movies:imdb:'))
        await require_cloud_reconciliation(self.db,self.owner.id,'mdblist')

        second={'show':{'title':'Ignore Me','ids':{'simkl':42}}}
        await record_unmatched_import(self.db,user_id=self.owner.id,provider='simkl',kind='shows',entry=second)
        await self.db.commit()
        review=(await self.db.execute(select(SyncReview).where(
            SyncReview.user_id==self.owner.id,SyncReview.provider=='simkl',SyncReview.kind=='unmatched_import'
        ))).scalar_one()
        ignored_response=await self.client.post(f'/tracking/recent-events/{review.id}',json={'action':'ignore'})
        self.assertEqual(ignored_response.status_code,200,ignored_response.text)
        self.assertIsNotNone((await self.db.execute(select(ProviderIgnore).where(
            ProviderIgnore.user_id==self.owner.id,ProviderIgnore.provider=='simkl'
        ))).scalar_one_or_none())

    async def test_unmatched_watch_item_can_be_silent_without_changing_other_import_notifications(self):
        from core.provider_matching import record_unmatched_import

        silent = {'movie': {'title': 'Unmatched Watch', 'ids': {'imdb': 'tt1111111'}}}
        self.assertTrue(await record_unmatched_import(
            self.db, user_id=self.owner.id, provider='trakt', kind='movies',
            entry=silent, notify=False,
        ))
        await self.db.commit()
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.provider == 'trakt',
            SyncReview.kind == 'unmatched_import',
        ))).scalars().all()
        self.assertEqual(reviews, [])

        visible = {'movie': {'title': 'Unmatched Rating', 'ids': {'imdb': 'tt2222222'}}}
        self.assertTrue(await record_unmatched_import(
            self.db, user_id=self.owner.id, provider='trakt', kind='movies',
            entry=visible,
        ))
        await self.db.commit()
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id,
            SyncReview.provider == 'trakt',
            SyncReview.kind == 'unmatched_import',
        ))).scalars().all()
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].payload['title'], 'Unmatched Rating')

    async def test_combined_list_and_anime_visibility_are_presentation_only(self):
        anime=Media(title='Fixture Anime',media_type=MediaType.series,tmdb_data={
            'genres':['Animation'],'original_language':'ja','origin_country':['JP'],
        })
        self.db.add(anime);await self.db.flush()
        self.db.add_all([
            TrackedEntry(user_id=self.owner.id,media_id=self.movie.id,status='completed'),
            TrackedEntry(user_id=self.owner.id,media_id=self.show.id,status='watching'),
            TrackedEntry(user_id=self.owner.id,media_id=anime.id,status='watching'),
        ]);await self.db.commit()
        combined=await self.client.get(f'/tracking/profile/{self.owner.username}/all')
        self.assertEqual({row['title'] for row in combined.json()['entries']},{'Fixture Film','Fixture Show'})
        self.assertTrue(combined.json()['combine_lists'])
        self.assertIsNotNone(await self.db.get(TrackedEntry,(await self.db.execute(select(TrackedEntry.id).where(TrackedEntry.media_id==anime.id))).scalar_one()))
        settings=await self.db.get(GlobalSettings,1)
        if settings is None:
            settings=GlobalSettings(id=1)
            self.db.add(settings)
        settings.show_anime=True;await self.db.commit()
        combined=await self.client.get(f'/tracking/profile/{self.owner.username}/all')
        self.assertIn('Fixture Anime',{row['title'] for row in combined.json()['entries']})

    async def test_public_people_search_and_one_way_follow(self):
        profile=(await self.db.execute(select(UserProfileData).where(UserProfileData.user_id==self.friend.id))).scalar_one()
        profile.privacy_level=PrivacyLevel.public;profile.display_name='Public Friend';profile.avatar_path='friend.png';await self.db.commit()
        legacy_search=await self.client.get('/tracking/people-search?q=Public')
        self.assertEqual(legacy_search.json()['results'],[])
        search=await self.client.get('/tracking/people-search',params={'q':self.friend.username})
        self.assertEqual(search.status_code,200,search.text)
        self.assertEqual(search.json()['results'][0]['username'],self.friend.username)
        follow=await self.client.post(f'/tracking/people/{self.friend.username}/follow')
        self.assertEqual(follow.status_code,200,follow.text)
        owner_person=await self.client.get(f'/tracking/people/{self.owner.username}')
        self.assertEqual(owner_person.status_code,200,owner_person.text)
        friend_card=next(person for person in owner_person.json()['people'] if person['username']==self.friend.username)
        self.assertEqual(friend_card['id'],self.friend.id)
        self.assertTrue(friend_card['has_avatar'])
        self.assertTrue(friend_card['following'])
        person=await self.client.get(f'/tracking/people/{self.friend.username}')
        self.assertTrue(person.json()['following'])
        unfollow=await self.client.delete(f'/tracking/people/{self.friend.username}/follow')
        self.assertEqual(unfollow.status_code,200,unfollow.text)

    async def test_stream_library_removal_is_scoped_to_the_observed_connection(self):


        nuvio_connection = MediaServerConnection(
            user_id=self.owner.id,
            type='nuvio',
            name='Nuvio source',
            url='https://nuvio.invalid',
            token='nuvio-test-token',
            server_user_id='1',
        )
        stremio_connection = MediaServerConnection(
            user_id=self.owner.id,
            type='stremio',
            name='Stremio source',
            url='https://api.strem.io',
            token='stremio-test-token',
        )
        self.db.add_all([nuvio_connection, stremio_connection])
        await self.db.flush()
        collection = Collection(user_id=self.owner.id, media_id=self.movie.id)
        self.db.add(collection)
        await self.db.flush()
        self.db.add_all([
            CollectionFile(
                collection_id=collection.id,
                connection_id=nuvio_connection.id,
                source=CollectionSource.nuvio,
                source_id='1:tt-fixture',
            ),
            CollectionFile(
                collection_id=collection.id,
                connection_id=stremio_connection.id,
                source=CollectionSource.stremio,
                source_id=f'{stremio_connection.id}:tt-fixture',
            ),
        ])
        await self.db.commit()

        removed = await server_sync._remove_stream_collection_sources(
            self.db,
            self.owner.id,
            nuvio_connection.id,
            source=CollectionSource.nuvio,
            removed_ids=set(),
            complete_snapshot_source_ids=set(),
        )
        await self.db.flush()
        self.assertEqual(removed, set())
        self.assertIsNotNone(await self.db.get(Collection, collection.id))
        files = (await self.db.execute(
            select(CollectionFile).where(CollectionFile.collection_id == collection.id)
        )).scalars().all()
        self.assertEqual([row.source for row in files], [CollectionSource.stremio])

        removed = await server_sync._remove_stream_collection_sources(
            self.db,
            self.owner.id,
            stremio_connection.id,
            source=CollectionSource.stremio,
            removed_ids=set(),
            complete_snapshot_source_ids=set(),
        )
        await self.db.flush()
        self.assertEqual(removed, {self.movie.id})
        self.assertIsNone(await self.db.get(Collection, collection.id))

    async def test_stream_library_fanout_requires_approved_source_and_target(self):
        from core import stremio

        source = MediaServerConnection(
            user_id=self.owner.id,
            type='nuvio',
            name='Nuvio source',
            url='https://nuvio.invalid',
            token='source-token',
            server_user_id='1',
        )
        target = MediaServerConnection(
            user_id=self.owner.id,
            type='stremio',
            name='Stremio target',
            url='https://api.strem.io',
            token='target-token',
            push_collection=True,
        )
        self.db.add_all([source, target])
        await self.db.flush()
        self.movie.tmdb_data = {'external_ids': {'imdb_id': 'tt1234567'}}
        collection = Collection(user_id=self.owner.id, media_id=self.movie.id)
        self.db.add(collection)
        await self.db.flush()
        self.db.add(CollectionFile(
            collection_id=collection.id,
            connection_id=source.id,
            source=CollectionSource.nuvio,
            source_id='tt1234567',
        ))
        source_baseline = StreamBaseline(
            connection_id=source.id,
            user_id=self.owner.id,
            approved=False,
            snapshot={},
        )
        target_baseline = StreamBaseline(
            connection_id=target.id,
            user_id=self.owner.id,
            approved=True,
            snapshot={},
        )
        self.db.add_all([source_baseline, target_baseline])
        await self.db.commit()

        with (patch.object(stremio, 'datastore_get', AsyncMock(return_value=[])),
              patch.object(stremio, 'datastore_put', AsyncMock()) as write):
            await outbound_sync.fan_out_streaming_library(
                self.db,
                self.owner.id,
                source.id,
                new_collected_ids={self.movie.id},
                removed_collected_ids=set(),
                api_key=None,
            )
            write.assert_not_awaited()
            self.assertIsNone((await self.db.execute(select(StreamingLibraryIntent).where(
                StreamingLibraryIntent.user_id == self.owner.id,
                StreamingLibraryIntent.media_id == self.movie.id,
            ))).scalar_one_or_none())

            source_baseline.approved = True
            target_baseline.approved = False
            await self.db.commit()
            await outbound_sync.fan_out_streaming_library(
                self.db,
                self.owner.id,
                source.id,
                new_collected_ids={self.movie.id},
                removed_collected_ids=set(),
                api_key=None,
            )
            write.assert_not_awaited()
            delivery = (await self.db.execute(select(StreamingLibraryDelivery).where(
                StreamingLibraryDelivery.connection_id == target.id,
            ))).scalar_one()
            self.assertEqual(delivery.state, 'pending')

            target_baseline.approved = True
            await self.db.commit()
            await outbound_sync.fan_out_streaming_library(
                self.db,
                self.owner.id,
                source.id,
                new_collected_ids={self.movie.id},
                removed_collected_ids=set(),
                api_key=None,
            )
            write.assert_awaited_once()
            self.assertEqual(delivery.state, 'applied')
            rows = (await self.db.execute(select(StreamingLibraryDelivery))).scalars().all()
            by_connection = {row.connection_id: row for row in rows}
            self.assertEqual(set(by_connection), {source.id, target.id})
            self.assertEqual(by_connection[source.id].state, 'observed')

    async def test_provider_library_delta_retries_failed_peer_without_another_pull(self):
        from core import stremio, nuvio

        source = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Nuvio source',
            url='https://nuvio.invalid', token='source-token', server_user_id='1')
        target = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Stremio target',
            url='https://api.strem.io', token='target-token', push_collection=True)
        self.movie.tmdb_data = {'external_ids': {'imdb_id': 'tt987650031'}}
        collection = Collection(user_id=self.owner.id, media_id=self.movie.id)
        self.db.add_all([source, target, collection])
        await self.db.flush()
        self.db.add(CollectionFile(collection_id=collection.id, connection_id=source.id,
            source=CollectionSource.nuvio, source_id='tt987650031'))
        observed_at = datetime(2026, 1, 1)
        self.db.add_all([
            StreamBaseline(connection_id=source.id, user_id=self.owner.id, approved=True,
                           snapshot={}, observed_at=observed_at),
            StreamBaseline(connection_id=target.id, user_id=self.owner.id, approved=True, snapshot={}),
            StreamingLibraryIntent(user_id=self.owner.id, media_id=self.movie.id, desired=False,
                                   updated_at=observed_at - timedelta(days=1)),
        ])
        await self.db.commit()
        intent = (await self.db.execute(select(StreamingLibraryIntent).where(
            StreamingLibraryIntent.user_id == self.owner.id,
            StreamingLibraryIntent.media_id == self.movie.id,
        ))).scalar_one()
        self.db.add(StreamingLibraryDelivery(intent_id=intent.id, connection_id=source.id,
            desired=False, state='pending', attempts=1, last_error='Stale local write'))
        await self.db.commit()

        class _Context:
            def __init__(self, db): self.db = db
            async def __aenter__(self): return self.db
            async def __aexit__(self, *_args): return False

        with (patch.object(stremio, 'datastore_get', AsyncMock(return_value=[])),
              patch.object(stremio, 'datastore_put', AsyncMock(side_effect=[RuntimeError('offline'), None])) as write,
              patch.object(nuvio, 'merge_library', AsyncMock()) as source_write):
            await outbound_sync.fan_out_streaming_library(
                self.db, self.owner.id, source.id,
                new_collected_ids={self.movie.id}, removed_collected_ids=set(), api_key=None,
            )
            delivery = (await self.db.execute(select(StreamingLibraryDelivery).where(
                StreamingLibraryDelivery.connection_id == target.id,
            ))).scalar_one()
            self.assertEqual((delivery.state, delivery.attempts), ('pending', 1))

            await scheduler._dispatch_pending_stream_actions_once(lambda: _Context(self.db))

        await self.db.refresh(delivery)
        self.assertEqual((delivery.state, delivery.attempts, delivery.last_error), ('applied', 2, None))
        self.assertEqual(write.await_count, 2)
        source_delivery = (await self.db.execute(select(StreamingLibraryDelivery).where(
            StreamingLibraryDelivery.connection_id == source.id,
        ))).scalar_one()
        self.assertEqual(source_delivery.state, 'observed')
        source_write.assert_not_awaited()

    async def test_provider_library_delta_preserves_newer_local_choice(self):
        from core import stremio

        source = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Nuvio source',
            url='https://nuvio.invalid', token='source-token', server_user_id='1')
        target = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Stremio target',
            url='https://api.strem.io', token='target-token', push_collection=True)
        self.db.add_all([source, target])
        await self.db.flush()
        observed_at = datetime(2026, 1, 1)
        self.db.add_all([
            StreamBaseline(connection_id=source.id, user_id=self.owner.id, approved=True,
                           snapshot={}, observed_at=observed_at),
            StreamBaseline(connection_id=target.id, user_id=self.owner.id, approved=True, snapshot={}),
            StreamingLibraryIntent(user_id=self.owner.id, media_id=self.movie.id, desired=False,
                                   updated_at=observed_at + timedelta(days=1)),
            Collection(user_id=self.owner.id, media_id=self.movie.id),
        ])
        await self.db.commit()

        with (patch.object(stremio, 'datastore_get', AsyncMock(return_value=[])),
              patch.object(stremio, 'datastore_put', AsyncMock()) as write):
            await outbound_sync.fan_out_streaming_library(
                self.db, self.owner.id, source.id,
                new_collected_ids={self.movie.id}, removed_collected_ids=set(), api_key=None,
            )

        intent = (await self.db.execute(select(StreamingLibraryIntent).where(
            StreamingLibraryIntent.user_id == self.owner.id,
            StreamingLibraryIntent.media_id == self.movie.id,
        ))).scalar_one()
        self.assertFalse(intent.desired)
        self.assertEqual((await self.db.execute(select(StreamingLibraryDelivery))).scalars().all(), [])
        write.assert_not_awaited()

    async def test_bounded_library_retry_rotates_past_a_failing_title(self):
        from core import stremio
        from core.streaming_library import dispatch_pending_library_deliveries

        second = Media(title='Second Retry Film', media_type=MediaType.movie,
                       tmdb_data={'external_ids': {'imdb_id': 'tt987650032'}})
        self.movie.tmdb_data = {'external_ids': {'imdb_id': 'tt987650031'}}
        connection = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Stremio',
            url='https://api.strem.io', token='target-token', push_collection=True)
        self.db.add_all([second, connection])
        await self.db.flush()
        intents = [
            StreamingLibraryIntent(user_id=self.owner.id, media_id=media.id, desired=True)
            for media in (self.movie, second)
        ]
        self.db.add_all(intents)
        await self.db.flush()
        deliveries = [StreamingLibraryDelivery(intent_id=intent.id, connection_id=connection.id,
            desired=True, state='pending') for intent in intents]
        self.db.add_all(deliveries)
        self.db.add(StreamBaseline(connection_id=connection.id, user_id=self.owner.id,
                                  approved=True, snapshot={}))
        await self.db.commit()

        with (patch.object(stremio, 'datastore_get', AsyncMock(return_value=[])),
              patch.object(stremio, 'datastore_put', AsyncMock(
                  side_effect=[RuntimeError('offline'), None, None])) as write):
            await dispatch_pending_library_deliveries(self.db, self.owner.id, limit=1)
            await self.db.refresh(deliveries[0])
            await self.db.refresh(deliveries[1])
            self.assertEqual((deliveries[0].state, deliveries[0].attempts), ('pending', 1))
            self.assertEqual((deliveries[1].state, deliveries[1].attempts), ('pending', 0))

            await dispatch_pending_library_deliveries(self.db, self.owner.id, limit=1)
            await self.db.refresh(deliveries[1])
            self.assertEqual((deliveries[1].state, deliveries[1].attempts), ('applied', 1))

            await dispatch_pending_library_deliveries(self.db, self.owner.id, limit=1)

        await self.db.refresh(deliveries[0])
        self.assertEqual((deliveries[0].state, deliveries[0].attempts), ('applied', 2))
        self.assertEqual(write.await_count, 3)

    async def test_title_exposes_available_catalogue_details(self):
        self.movie.original_title = 'Original Fixture Film'
        self.movie.runtime = 125
        self.movie.tmdb_rating = 7.25
        self.movie.tagline = 'A fixture worth tracking.'
        self.movie.imdb_id = 'tt1234567'
        self.movie.tmdb_data = {
            'original_language': 'en',
            'production_companies': [{'id': 7, 'name': 'Fixture Studio'}],
        }
        await self.db.commit()

        res = await self.client.get(f'/tracking/title/{self.movie.id}')
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        self.assertEqual(payload['original_title'], 'Original Fixture Film')
        self.assertEqual(payload['runtime'], 125)
        self.assertEqual(payload['tmdb_score'], 7.25)
        self.assertEqual(payload['tagline'], 'A fixture worth tracking.')
        self.assertEqual(payload['original_language'], 'en')
        self.assertEqual(payload['studios'][0]['name'], 'Fixture Studio')
        self.assertEqual(payload['imdb_id'], 'tt1234567')

    async def test_anonymous_requires_instance_switch(self):
        self.viewer=None
        res=await self.client.get('/tracking/catalog')
        self.assertEqual(res.status_code,401)

    async def test_title_projects_next_airing_episode_without_loading_episode_layout(self):
        today = date.today()
        next_day = today + timedelta(days=3)
        self.show.tmdb_id = 12345
        self.show.status = 'Returning Series'
        self.show.tmdb_data = {'seasons': [{'season_number': 3, 'episode_count': 8,
                                           'air_date': (today - timedelta(days=14)).isoformat()}]}
        self.show.tvdb_air_schedule = {'time': '20:00', 'zone': 'UTC'}
        canonical = Show(title=self.show.title, tmdb_id=self.show.tmdb_id)
        self.db.add(canonical)
        await self.db.flush()
        self.db.add(Media(title='Next Episode', media_type=MediaType.episode, show_id=canonical.id,
                          season_number=3, episode_number=4, release_date=next_day.isoformat()))
        await self.db.commit()

        response = await self.client.get(f'/tracking/title/{self.show.id}?episodes=false')
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertFalse(result['episodes_loaded'])
        self.assertEqual(result['seasons'][0]['episodes'], [])
        airing = result['primary']['series_airing']
        self.assertEqual(result['series_airing'], airing)
        self.assertEqual((airing['season_number'], airing['episode_number']), (3, 4))
        self.assertEqual(airing['air_date'], next_day.isoformat())
        self.assertEqual(datetime.fromisoformat(airing['air_at']),
                         datetime.combine(next_day, datetime.min.time(), timezone.utc) + timedelta(hours=20))

    async def test_delete_clears_tracking_but_preserves_library_and_catalogue(self):
        await self.save(self.movie,status='completed',manual_score=8,notes='delete this')
        self.db.add(Collection(user_id=self.owner.id,media_id=self.movie.id))
        self.db.add(WatchEvent(user_id=self.owner.id,media_id=self.movie.id,completed=True))
        await self.db.commit()
        denied=await self.client.delete(f'/tracking/entry/{self.movie.id}')
        self.assertEqual(denied.status_code,409)
        res=await self.client.delete(f'/tracking/entry/{self.movie.id}?confirmed=true')
        self.assertEqual(res.status_code,200,res.text)
        self.assertTrue(res.json()['library_preserved'])
        for model in (TrackedEntry,Rating,WatchEvent,TrackingActivity):
            self.assertEqual((await self.db.execute(select(model).where(model.user_id==self.owner.id,model.media_id==self.movie.id))).scalars().all(),[])
        self.assertIsNotNone((await self.db.execute(select(Collection).where(Collection.user_id==self.owner.id,Collection.media_id==self.movie.id))).scalar_one_or_none())
        self.assertIsNotNone((await self.db.execute(select(TrackingDeletion).where(TrackingDeletion.user_id==self.owner.id,TrackingDeletion.media_id==self.movie.id))).scalar_one_or_none())
        self.assertIsNotNone(await self.db.get(Media,self.movie.id))

    async def test_deletion_waits_only_for_push_enabled_stream_connections(self):
        disabled=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Read only',
            url='https://example.test',token='fixture',push_watched=False,push_playback=False)
        enabled=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Outbound',
            url='https://example.test',token='fixture',push_watched=True,push_playback=False)
        self.movie.tmdb_id=987654289
        self.movie.imdb_id='tt-readd-target'
        self.db.add_all([disabled,enabled]);await self.db.commit()
        await self.save(self.movie,status='completed')

        result=await self.client.delete(f'/tracking/entry/{self.movie.id}?confirmed=true')
        self.assertEqual(result.status_code,200,result.text)
        marker=(await self.db.execute(select(TrackingDeletion).where(
            TrackingDeletion.user_id==self.owner.id,TrackingDeletion.media_id==self.movie.id))).scalar_one()
        self.assertEqual(marker.pending_connections,[f'connection:{enabled.id}'])
        actions=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.action=='reset'))).scalars().all()
        self.assertEqual({action.connection_id for action in actions},{enabled.id})

    async def test_history_import_ignores_library_only_items_and_deleted_items(self):
        self.db.add(Collection(user_id=self.owner.id,media_id=self.movie.id))
        await self.db.commit()
        res=await self.client.post('/tracking/import-history')
        self.assertEqual(res.json()['added'],0)
        resurrected=(await self.db.execute(select(WatchEvent.id).where(WatchEvent.user_id==self.owner.id,WatchEvent.media_id==self.movie.id))).scalars().all()
        self.assertEqual(resurrected,[])
        self.db.add(WatchEvent(user_id=self.owner.id,media_id=self.movie.id,completed=True,watched_at=None))
        await self.db.commit()
        res=await self.client.post('/tracking/import-history')
        self.assertEqual(res.json()['added'],1)
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.user_id==self.owner.id))).scalar_one()
        self.assertEqual(entry.status,'completed')
        self.assertIsNone(entry.start_date);self.assertEqual(entry.finish_date, datetime.now(timezone.utc).date())
        await self.client.delete(f'/tracking/entry/{self.movie.id}?confirmed=true')
        self.db.add(WatchEvent(user_id=self.owner.id,media_id=self.movie.id,completed=True))
        await self.db.commit()
        res=await self.client.post('/tracking/import-history')
        self.assertEqual(res.json()['added'],0)

    async def test_season_progress_is_cumulative_and_rollback_preserves_completed(self):
        self.show.tmdb_id=987654321
        self.show.tmdb_data={'tracking_catalogue_refreshed_at':datetime.now().isoformat()}
        series=Show(title='Fixture Show',tmdb_id=self.show.tmdb_id)
        self.db.add(series);await self.db.flush()
        episodes=[]
        for season,number,released in [(0,1,'2020-01-01'),(1,1,'2020-01-01'),(1,2,'2020-01-02'),(2,1,'2021-01-01'),(2,2,'2999-01-01')]:
            episode=Media(title=f'{season}/{number}',media_type=MediaType.episode,show_id=series.id,season_number=season,episode_number=number,release_date=released)
            self.db.add(episode);episodes.append(episode)
        await self.db.commit()
        url=f'/tracking/entry/{self.show.id}/season/'
        res=await self.client.patch(url+'2',json={'watched':True})
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json()['progress'],3)
        self.assertEqual(res.json()['status'],'completed')
        ids=set((await self.db.execute(select(WatchEvent.media_id).where(WatchEvent.user_id==self.owner.id))).scalars())
        self.assertEqual(ids,{e.id for e in episodes[1:4]})
        marked_events=(await self.db.execute(select(WatchEvent).where(
            WatchEvent.user_id==self.owner.id,WatchEvent.media_id.in_([e.id for e in episodes[1:4]])
        ))).scalars().all()
        self.assertTrue(all(event.watched_at is not None and event.date_inferred for event in marked_events))
        res=await self.client.patch(url+'1',json={'watched':False})
        self.assertEqual(res.status_code,409,res.text)
        res=await self.client.patch(url+'1',json={'watched':False,'confirm_rollback':True})
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(self.local_outbound.await_args.args[0], self.owner.id)
        self.assertEqual(self.local_outbound.await_args.kwargs['removed_watched_ids'],
            {e.id for e in episodes[1:4]})
        self.assertEqual(self.local_outbound.await_args.kwargs['delivery_job_id'],
            res.json()['delivery_job_id'])
        self.assertEqual(res.json()['progress'],0)
        self.assertEqual(res.json()['status'],'completed')
        ids=(await self.db.execute(select(WatchEvent.id).where(WatchEvent.user_id==self.owner.id))).scalars().all()
        self.assertEqual(ids,[])

    async def test_episode_controls_confirm_prefix_rollback_and_keep_dropped_status(self):
        self.show.tmdb_id = 987654322
        canonical = Show(title='Contiguous progress', tmdb_id=self.show.tmdb_id)
        self.db.add(canonical); await self.db.flush()
        episodes = [Media(title=f'S{sn}E{en}', media_type=MediaType.episode, show_id=canonical.id,
                          season_number=sn, episode_number=en, release_date='2020-01-01')
                    for sn in (1, 2, 3) for en in (1, 2)]
        self.db.add_all(episodes)
        self.show.tmdb_data = {'tracking_catalogue_refreshed_at': datetime.now().isoformat(),
                              'seasons': [{'season_number': sn, 'episode_count': 2} for sn in (1, 2, 3)]}
        await self.db.commit()
        self.assertEqual((await self.save(self.show, status='dropped', progress=6)).status_code, 200)
        events = (await self.db.execute(select(WatchEvent).where(WatchEvent.user_id == self.owner.id,
            WatchEvent.media_id.in_([ep.id for ep in episodes])))).scalars().all()
        for event in events:
            event.watched_at = datetime(2021, 1, 1)
        await self.db.commit()
        url = f'/tracking/entry/{self.show.id}/episode/'
        denied = await self.client.patch(url+str(episodes[1].id), json={'watched': False})
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertEqual(denied.json()['detail']['code'], 'watch_rollback_required')
        self.assertEqual(len((await self.db.execute(select(WatchEvent).where(
            WatchEvent.user_id == self.owner.id))).scalars().all()), 6)
        response = await self.client.patch(url+str(episodes[1].id), json={'watched': False, 'confirm_rollback': True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()['status'], response.json()['progress']), ('dropped', 1))
        self.assertEqual(self.local_outbound.await_args.kwargs['removed_watched_ids'], {ep.id for ep in episodes[1:]})
        kept = (await self.db.execute(select(WatchEvent).where(WatchEvent.user_id == self.owner.id))).scalars().all()
        self.assertEqual([event.media_id for event in kept], [episodes[0].id])
        self.assertEqual(kept[0].watched_at, datetime(2021, 1, 1))
        forward = await self.client.patch(url+str(episodes[4].id), json={'watched': True})
        self.assertEqual(forward.status_code, 200, forward.text)
        self.assertEqual((forward.json()['status'], forward.json()['progress']), ('dropped', 5))
        ids = set((await self.db.execute(select(WatchEvent.media_id).where(WatchEvent.user_id == self.owner.id))).scalars())
        self.assertEqual(ids, {ep.id for ep in episodes[:5]})
        full = await self.client.patch(url+str(episodes[5].id), json={'watched': True})
        self.assertEqual((full.json()['status'], full.json()['progress']), ('dropped', 6))
        # Repair an older isolated hole without truncating later real watches.
        await self.db.execute(delete(WatchEvent).where(WatchEvent.user_id == self.owner.id,
                                                       WatchEvent.media_id == episodes[1].id))
        await self.db.commit()
        repaired = await self.client.patch(url+str(episodes[1].id), json={'watched': True})
        self.assertEqual((repaired.json()['status'], repaired.json()['progress']), ('dropped', 6))
        ids = set((await self.db.execute(select(WatchEvent.media_id).where(WatchEvent.user_id == self.owner.id))).scalars())
        self.assertEqual(ids, {ep.id for ep in episodes})
        # Season buttons share the same status-preserving prefix path.
        season = await self.client.patch(f'/tracking/entry/{self.show.id}/season/2',
                                         json={'watched': False, 'confirm_rollback': True})
        self.assertEqual((season.json()['status'], season.json()['progress']), ('dropped', 2))

    async def test_episode_control_keeps_completed_status_and_manual_season_finish_date(self):
        self.show.tmdb_id = 987654323
        canonical = Show(title='Completed history correction', tmdb_id=self.show.tmdb_id)
        self.db.add(canonical); await self.db.flush()
        episodes = [Media(title=f'E{en}', media_type=MediaType.episode, show_id=canonical.id,
                          season_number=1, episode_number=en, release_date='2020-01-01') for en in (1, 2, 3)]
        self.db.add_all(episodes)
        self.show.tmdb_data = {'tracking_catalogue_refreshed_at': datetime.now().isoformat(),
                              'seasons': [{'season_number': 1, 'episode_count': 3}]}
        await self.db.commit()
        editor=await self.client.get(f'/tracking/entry/{self.show.id}/series-editor')
        self.assertEqual(editor.status_code,200,editor.text)
        context=editor.json()
        saved=await self.save(self.show,status='completed',finish_date='2021-01-01',
            series_editor={'revision':context['revision'],'order':context['order'],
                'seasons':[{'season_number':1,'membership':context['seasons'][0]['membership'],
                    'completion_date':'2021-01-01'}]})
        self.assertEqual(saved.status_code,200,saved.text)
        response = await self.client.patch(f'/tracking/entry/{self.show.id}/episode/{episodes[1].id}',
                                           json={'watched': False, 'confirm_rollback': True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()['status'], response.json()['progress']), ('completed', 1))
        self.assertEqual(response.json()['finish_date'], '2021-01-01')

    async def test_movie_progress_works_without_release_metadata_and_stops_at_one(self):
        self.movie.release_date=None
        await self.db.commit()
        added=await self.save(self.movie,status='paused')
        self.assertEqual(added.status_code,200,added.text)
        initial=(await self.client.get(f'/tracking/profile/{self.owner.username}/movie')).json()['entries'][0]
        self.assertEqual(initial['progress'],0)
        watched=await self.save(self.movie,progress=1)
        self.assertEqual(watched.status_code,200,watched.text)
        self.assertEqual(watched.json()['status'],'completed')
        result=(await self.client.get(f'/tracking/profile/{self.owner.username}/movie')).json()['entries'][0]
        self.assertEqual(result['progress'],1)
        self.assertEqual((await self.db.execute(select(WatchEvent.media_id).where(
            WatchEvent.user_id==self.owner.id))).scalars().all(),[self.movie.id])
        movie_event=(await self.db.execute(select(WatchEvent).where(
            WatchEvent.user_id==self.owner.id,WatchEvent.media_id==self.movie.id
        ))).scalar_one()
        self.assertIsNotNone(movie_event.watched_at)
        self.assertTrue(movie_event.date_inferred)
        over_limit=await self.save(self.movie,progress=2)
        self.assertEqual(over_limit.status_code,409,over_limit.text)

    async def test_movie_status_controls_progress_and_never_claims_episode_activity(self):
        completed=await self.save(self.movie,status='completed')
        self.assertEqual(completed.status_code,200,completed.text)
        self.assertEqual(completed.json()['progress'],1)
        watching=await self.save(self.movie,status='watching')
        self.assertEqual(watching.status_code,200,watching.text)
        self.assertEqual(watching.json()['progress'],0)
        history=(await self.db.execute(select(WatchEvent.id).where(
            WatchEvent.user_id==self.owner.id,WatchEvent.media_id==self.movie.id))).scalars().all()
        self.assertEqual(len(history),1)
        activity=(await self.client.get(f'/tracking/people/{self.owner.username}')).json()['recent_activity'][0]
        self.assertEqual(activity['status'],'watching')
        self.assertEqual(activity['payload']['episodes_watched'],0)
        self.assertEqual((await self.save(self.movie,status='paused')).json()['progress'],0)
        self.assertEqual((await self.save(self.movie,status='dropped')).json()['progress'],0)
        self.assertEqual((await self.save(self.movie,status='planning')).json()['progress'],0)
        self.assertEqual((await self.save(self.movie,status='completed')).json()['progress'],1)

    async def test_local_tracking_delivery_uses_only_changed_fields_after_save(self):
        response = await self.save(self.movie, progress=1, manual_score=8)
        self.assertEqual(response.status_code, 200, response.text)
        job_id = response.json()['delivery_job_id']
        job_response = await self.client.get(f'/tracking/delivery/{job_id}')
        self.assertEqual(job_response.status_code, 200, job_response.text)
        self.assertEqual(job_response.json()['state'], 'queued')
        self.assertEqual(job_response.json()['media_id'], self.movie.id)
        self.local_outbound.assert_awaited_once()
        self.assertEqual(self.local_outbound.await_args.args, (
            self.owner.id, {self.movie.id}, {(self.movie.id, None): 8}, set(),
        ))
        self.assertEqual(self.local_outbound.await_args.kwargs['delivery_job_id'], job_id)
        rating = (await self.db.execute(select(Rating).where(
            Rating.user_id == self.owner.id, Rating.media_id == self.movie.id,
        ))).scalar_one()
        rated_at = rating.rated_at
        self.local_outbound.reset_mock()
        response = await self.save(self.movie, notes='Updated privately')
        self.assertEqual(response.status_code, 200, response.text)
        no_op_job = await self.client.get(f"/tracking/delivery/{response.json()['delivery_job_id']}")
        self.assertEqual(no_op_job.json()['state'], 'no_external_changes')
        self.local_outbound.assert_not_awaited()
        await self.db.refresh(rating)
        self.assertEqual(rating.rated_at, rated_at)

    async def test_pending_completed_watch_write_is_in_delivery_receipt_and_connection_queue(self):
        from models.watch_intent import WatchIntent

        connection = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Living Room',
            url='https://example.test', token='fixture', push_watched=True)
        self.db.add(connection)
        await self.db.commit()

        completed = await self.save(self.movie, status='completed')
        self.assertEqual(completed.status_code, 200, completed.text)
        job = (await self.db.execute(select(TrackingDeliveryJob).where(
            TrackingDeliveryJob.id == completed.json()['delivery_job_id'],
        ))).scalar_one()
        intent = (await self.db.execute(select(WatchIntent).where(
            WatchIntent.user_id == self.owner.id,
            WatchIntent.connection_id == connection.id,
            WatchIntent.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(intent.state, 'pending')
        self.assertEqual(job.state, 'queued')
        self.assertEqual(job.changes['watch_intents'], [{'id': intent.id}])

        outbound = (await self.client.get('/tracking/recent-events')).json()['outbound']
        self.assertEqual(len(outbound), 1)
        self.assertEqual(outbound[0]['media_id'], self.movie.id)
        self.assertEqual(outbound[0]['deliveries'], [{
            'connection': 'Living Room', 'state': 'pending', 'attempts': 0, 'error': None,
        }])
        self.local_outbound.assert_awaited_once()

    async def test_pending_episode_watch_writes_group_under_one_tracked_series_card(self):
        from models.watch_intent import WatchIntent

        tmdb_id = 987654398
        self.show.tmdb_id = tmdb_id
        self.show.title = 'Reacher'
        canonical_show = Show(title='Reacher', tmdb_id=tmdb_id)
        self.db.add(canonical_show)
        await self.db.flush()
        episodes = [Media(title=f'Reacher S1E{number}', media_type=MediaType.episode,
            show_id=canonical_show.id, season_number=1, episode_number=number)
            for number in range(1, 4)]
        connection = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Living Room',
            url='https://example.test', token='fixture', push_watched=True)
        self.db.add_all([*episodes, connection, TrackedEntry(user_id=self.owner.id,
            media_id=self.show.id, status='watching', progress=3)])
        await self.db.flush()
        self.db.add_all([WatchIntent(user_id=self.owner.id, connection_id=connection.id,
            media_id=episode.id, desired_watched=True, state='pending') for episode in episodes])
        await self.db.commit()

        outbound = (await self.client.get('/tracking/recent-events')).json()['outbound']
        self.assertEqual(len(outbound), 1)
        self.assertEqual(outbound[0]['media_id'], self.show.id)
        self.assertEqual(outbound[0]['title'], 'Reacher')
        self.assertEqual(outbound[0]['deliveries'], [{
            'connection': 'Living Room', 'state': 'pending', 'attempts': 0, 'error': None,
        }])

    async def test_completed_series_fanout_and_rollback_share_canonical_episode_ids(self):
        self.show.tmdb_id = 987654321
        self.show.tmdb_data = {'tracking_catalogue_refreshed_at': datetime.now().isoformat()}
        series = Show(title='Fixture Show', tmdb_id=self.show.tmdb_id)
        self.db.add(series)
        await self.db.flush()
        episodes = [
            Media(title=f'Episode {number}', media_type=MediaType.episode,
                  show_id=series.id, season_number=1, episode_number=number,
                  release_date=f'2020-01-0{number}')
            for number in (1, 2)
        ]
        self.db.add_all(episodes)
        await self.db.commit()

        await self.save(self.show, status='watching')
        self.local_outbound.reset_mock()
        completed = await self.save(self.show, status='completed')
        self.assertEqual(completed.status_code, 200, completed.text)
        episode_ids = {episode.id for episode in episodes}
        self.local_outbound.assert_awaited_once()
        self.assertEqual(self.local_outbound.await_args.args[1], episode_ids)
        self.assertEqual(self.local_outbound.await_args.kwargs['removed_watched_ids'], set())
        completion_job = (await self.db.execute(select(TrackingDeliveryJob).where(
            TrackingDeliveryJob.id == completed.json()['delivery_job_id'],
        ))).scalar_one()
        self.assertEqual(set(completion_job.changes['watched_media_ids']), episode_ids)

        self.local_outbound.reset_mock()
        reverted = await self.save(self.show, progress=0, confirm_rollback=True)
        self.assertEqual(reverted.status_code, 200, reverted.text)
        self.local_outbound.assert_awaited_once()
        self.assertEqual(self.local_outbound.await_args.args[1], set())
        self.assertEqual(self.local_outbound.await_args.kwargs['removed_watched_ids'], episode_ids)
        rollback_job = (await self.db.execute(select(TrackingDeliveryJob).where(
            TrackingDeliveryJob.id == reverted.json()['delivery_job_id'],
        ))).scalar_one()
        self.assertEqual(set(rollback_job.changes['removed_watched_media_ids']), episode_ids)

    async def test_external_tracking_write_scope_is_narrow_and_returns_delivery_receipt(self):
        response = await self.client.patch(f'/tracking/entry/{self.movie.id}/external', json={
            'status': 'watching', 'manual_score': 8,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsInstance(response.json()['delivery_job_id'], int)
        rejected = await self.client.patch(f'/tracking/entry/{self.movie.id}/external', json={
            'notes': 'not permitted by tracking:write',
        })
        self.assertEqual(rejected.status_code, 422, rejected.text)

    async def test_direct_rating_changes_dispatch_after_local_save(self):
        payload = {'media_id': self.movie.id, 'media_type': 'movie', 'rating': 7, 'review': 'First'}
        response = await self.client.post('/ratings', json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.local_outbound.assert_awaited_once_with(
            self.owner.id, set(), {(self.movie.id, None): 7}, set(),
        )
        self.local_outbound.reset_mock()
        response = await self.client.post('/ratings', json={**payload, 'review': 'Updated'})
        self.assertEqual(response.status_code, 200, response.text)
        self.local_outbound.assert_not_awaited()
        response = await self.client.delete('/ratings', params={
            'media_id': self.movie.id, 'media_type': 'movie',
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.local_outbound.assert_awaited_once_with(
            self.owner.id, set(), {}, {(self.movie.id, None)},
        )

    async def test_series_progress_advances_from_paused_status_and_ignores_future_episodes(self):
        self.show.tmdb_id=987654322
        self.show.tmdb_data={'tracking_catalogue_refreshed_at':datetime.now().isoformat(),
                             'tracking_episode_ids':[987654323,987654324]}
        series=Show(title='Fixture Show',tmdb_id=self.show.tmdb_id)
        self.db.add(series);await self.db.flush()
        self.db.add_all([
            Media(title='Released',media_type=MediaType.episode,tmdb_id=987654323,show_id=series.id,
                  season_number=1,episode_number=1,release_date='2020-01-01'),
            Media(title='Future',media_type=MediaType.episode,tmdb_id=987654324,show_id=series.id,
                  season_number=1,episode_number=2,release_date='2999-01-01'),
        ]);await self.db.commit()
        await self.save(self.show,status='paused')
        advanced=await self.save(self.show,progress=1)
        self.assertEqual(advanced.status_code,200,advanced.text)
        self.assertEqual(advanced.json()['status'],'completed')
        result=(await self.client.get(f'/tracking/profile/{self.owner.username}/series')).json()['entries'][0]
        self.assertEqual(result['season_position'],'S1E1')
        self.assertEqual(result['released_episodes'],1)
        self.assertEqual((await self.save(self.show,progress=2)).status_code,409)

    async def _assert_regular_sync_accepts_changed_watch_date(self, provider):
        from core.tracking_snapshot import observe_stream_snapshot, changed_watch_rows_from_source


        now = datetime.now(timezone.utc).replace(tzinfo=None)
        old_date = now - timedelta(days=2)
        fresh_date = now - timedelta(minutes=10)
        self.movie.tmdb_id = 987654398
        conn = MediaServerConnection(user_id=self.owner.id, type=provider, name='Watch source',
            url='https://example.test', token='fixture', sync_watched=True, sync_playback=False)
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.movie.id,
            status='planning', progress=0, status_source='local',
            status_changed_at=now - timedelta(minutes=20))
        self.db.add_all([conn, entry, WatchEvent(user_id=self.owner.id,
            media_id=self.movie.id, completed=True, watched_at=old_date)])
        await self.db.flush()
        old = {'content_id': 'tt-repeat-watch', 'content_type': 'movie',
               'watched_at': old_date.isoformat()}
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            observed_at=now - timedelta(hours=1), snapshot={
                'mappings': {'tt-repeat-watch': self.movie.tmdb_id},
                'watched': ['tt-repeat-watch:None:None'],
                'records': {'watched': [old], 'library': [], 'progress': []}})
        self.db.add(baseline)
        await self.db.commit()
        fresh = {**old, 'watched_at': fresh_date.isoformat()}
        mappings = {'tt-repeat-watch': self.movie.tmdb_id}
        history = await changed_watch_rows_from_source(self.db, conn, [fresh])
        self.assertEqual(history, [fresh])
        added = await server_sync._apply_nuvio_watch_history(
            self.db, self.owner.id, history, {}, mappings, include_unknown_dates=True)
        self.assertEqual(added, {self.movie.id})
        accepted = await observe_stream_snapshot(
            self.db, conn, [], [fresh], [], mappings, sync_playback=False)
        await self.db.refresh(entry)
        self.assertEqual((entry.status, entry.progress, entry.status_source),
                         ('completed', 1, f'{provider}:{conn.id}'))
        self.assertEqual(accepted, {self.movie.id})

        # An unchanged poll must preserve a subsequent local correction.
        entry.status = 'planning'
        entry.progress = 0
        entry.finish_date = None
        entry.status_source = 'local'
        entry.status_changed_at = now + timedelta(minutes=1)
        await self.db.commit()
        repeated = await observe_stream_snapshot(
            self.db, conn, [], [fresh], [], mappings, sync_playback=False)
        self.assertEqual(repeated, set())
        self.assertEqual((entry.status, entry.progress, entry.finish_date), ('planning', 0, None))
        # A changed but older historical date also cannot override that correction.
        stale = await observe_stream_snapshot(
            self.db, conn, [], [old], [], mappings, sync_playback=False)
        self.assertEqual(stale, set())
        self.assertEqual((entry.status, entry.progress, entry.finish_date), ('planning', 0, None))
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.user_id == self.owner.id, SyncReview.kind == 'conflict'))).scalars().all()
        self.assertEqual(reviews, [])

    async def _assert_new_stream_completion_follows_through(self, provider):
        from contextlib import asynccontextmanager, ExitStack
        from models.watch_intent import WatchIntent

        self.movie.tmdb_id = 987654397
        source = MediaServerConnection(user_id=self.owner.id, type=provider, name='Source',
            url='https://example.test', token='fixture', server_user_id='1',
            sync_watched=True, sync_playback=False, sync_collection=False)
        target = MediaServerConnection(user_id=self.owner.id,
            type='stremio' if provider == 'nuvio' else 'nuvio', name='Destination',
            url='https://example.test', token='fixture', push_watched=True)
        self.db.add_all([source, target]); await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=source.id,
            approved=True, observed_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1), snapshot={}))
        job = SyncJob(user_id=self.owner.id, connection_id=source.id,
            source=CollectionSource(provider), status=SyncStatus.pending, job_type='pull')
        self.db.add(job); await self.db.commit()
        row = {'content_id': 'tt-new-completion', 'content_type': 'movie',
               'title': self.movie.title,
               'watched_at': (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)).isoformat()}
        data = {'library': [], 'watched': [row], 'progress': []}

        @asynccontextmanager
        async def session():
            yield self.db

        with ExitStack() as stack:
            stack.enter_context(patch.object(server_sync, 'async_sessionmaker', return_value=session))
            stack.enter_context(patch.object(settings_store, 'get_effective_tmdb_key', AsyncMock(return_value='fixture')))
            stack.enter_context(patch.object(server_sync, '_resolve_nuvio_tmdb_ids',
                AsyncMock(return_value={'tt-new-completion': self.movie.tmdb_id})))
            # Metadata is already in the fixture; exercise the real history,
            # reconciliation, notification and durable outbound queue together.
            stack.enter_context(patch.object(server_sync, 'sync_items', AsyncMock(return_value=[])))
            stack.enter_context(patch('core.stream_actions.dispatch_stream_actions', AsyncMock()))
            dispatch = stack.enter_context(patch('core.watch_intents.dispatch_watch_intents', AsyncMock()))
            fanout = stack.enter_context(patch.object(outbound_sync, 'fan_out_changes', AsyncMock()))
            stack.enter_context(patch('core.streaming_library.retry_pending_library_deliveries', AsyncMock()))
            stack.enter_context(patch.object(server_sync, 'pre_cache_all_collected_bg', AsyncMock()))
            if provider == 'nuvio':
                stack.enter_context(patch.object(server_sync.nuvio, 'pull_sync_data', AsyncMock(return_value=(None, data))))
                run = server_sync._run_nuvio_sync
            else:
                stack.enter_context(patch.object(server_sync, '_pull_stremio_items',
                    AsyncMock(side_effect=lambda *a, **k: ([{'_id': row['content_id']}], True, datetime.now(timezone.utc).replace(tzinfo=None)))))
                stack.enter_context(patch.object(server_sync, '_stremio_records',
                    AsyncMock(return_value=([], [row], [], set()))))
                run = server_sync._run_stremio_sync
            await run(self.owner.id, job.id, 0, 0, connection_id=source.id)
            await self.db.refresh(job)
            self.assertEqual(job.status, SyncStatus.completed, job.error_message)
            self.assertEqual((job.stats['succeeded'], job.stats['failed']), (1, 0))
            entry = (await self.db.execute(select(TrackedEntry).where(
                TrackedEntry.user_id == self.owner.id, TrackedEntry.media_id == self.movie.id))).scalar_one()
            self.assertEqual((entry.status, entry.progress, entry.status_source),
                ('completed', 1, f'{provider}:{source.id}'))
            prompts = (await self.db.execute(select(SyncReview).where(
                SyncReview.user_id == self.owner.id, SyncReview.kind == 'rating_needed'))).scalars().all()
            self.assertEqual([(p.media_id, p.provider, p.payload['push_state']) for p in prompts],
                [(self.movie.id, provider, 'pending')])
            intents = (await self.db.execute(select(WatchIntent).where(
                WatchIntent.user_id == self.owner.id))).scalars().all()
            self.assertEqual([(i.connection_id, i.media_id, i.desired_watched, i.state) for i in intents],
                [(target.id, self.movie.id, True, 'pending')])
            dispatch.assert_awaited_once()
            self.assertEqual(fanout.await_args.args[3], {self.movie.id})
            dispatch.reset_mock(); fanout.reset_mock()
            job = SyncJob(user_id=self.owner.id, connection_id=source.id,
                source=CollectionSource(provider), status=SyncStatus.pending, job_type='pull')
            self.db.add(job); await self.db.commit()
            await run(self.owner.id, job.id, 0, 0, connection_id=source.id)
            await self.db.refresh(job)
            self.assertEqual((job.stats['succeeded'], job.stats['failed']), (0, 0))
            dispatch.assert_not_awaited(); fanout.assert_not_awaited()
            self.assertEqual(len((await self.db.execute(select(SyncReview).where(
                SyncReview.user_id == self.owner.id, SyncReview.kind == 'rating_needed'))).scalars().all()), 1)

    async def test_new_nuvio_completion_counts_notifies_and_queues_stremio(self):
        await self._assert_new_stream_completion_follows_through('nuvio')

    async def test_new_stremio_completion_counts_notifies_and_queues_nuvio(self):
        await self._assert_new_stream_completion_follows_through('stremio')

    async def test_regular_nuvio_sync_accepts_changed_watch_date(self):
        await self._assert_regular_sync_accepts_changed_watch_date('nuvio')

    async def test_regular_stremio_sync_accepts_changed_watch_date(self):
        await self._assert_regular_sync_accepts_changed_watch_date('stremio')

    async def test_snapshot_first_empty_and_partial_pull_cannot_remove_tracking(self):
        from core.tracking_snapshot import observe_stream_snapshot
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Test only',url='https://example.test',token='fixture',push_playback=True)
        self.db.add(conn);await self.db.commit()
        await self.save(self.movie,status='watching')
        await observe_stream_snapshot(self.db,conn,[],[],[],{},complete=False)
        self.assertIsNone(await self.db.get(StreamBaseline,conn.id))
        await observe_stream_snapshot(self.db,conn,[],[],[],{})
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.user_id==self.owner.id))).scalar_one()
        self.assertEqual(entry.status,'watching')
        baseline=await self.db.get(StreamBaseline,conn.id)
        self.assertFalse(baseline.approved)
        reviews=(await self.db.execute(select(SyncReview).where(SyncReview.user_id==self.owner.id))).scalars().all()
        self.assertEqual([(r.kind,r.state) for r in reviews],[('initial_import','pending')])

    async def test_verified_removal_auto_confirms_only_after_initial_approval(self):
        from core.tracking_snapshot import observe_stream_snapshot
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Test only',url='https://example.test',token='fixture',push_playback=True)
        self.movie.tmdb_id=987654320
        self.db.add_all([conn,TrackingPreferences(user_id=self.owner.id,auto_confirm=True)])
        await self.db.commit()
        await self.save(self.movie,status='watching')
        row={'content_id':'tt-fixture','content_type':'movie','position':30,'duration':100}
        await observe_stream_snapshot(self.db,conn,[],[],[row],{'tt-fixture':self.movie.tmdb_id})
        baseline=await self.db.get(StreamBaseline,conn.id)
        baseline.approved=True
        baseline.observed_at=datetime.now()+timedelta(seconds=1)
        await self.db.commit()
        await observe_stream_snapshot(self.db,conn,[],[],[],{},complete=False)
        self.assertIn('tt-fixture',baseline.snapshot['progress'])
        await observe_stream_snapshot(self.db,conn,[],[],[],{})
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.user_id==self.owner.id))).scalar_one()
        self.assertEqual(entry.status,'dropped')
        review=(await self.db.execute(select(SyncReview).where(SyncReview.kind=='playback_removed',SyncReview.user_id==self.owner.id))).scalar_one()
        self.assertEqual(review.state,'confirmed')
        activity=(await self.db.execute(select(TrackingActivity).where(TrackingActivity.user_id==self.owner.id,TrackingActivity.status=='dropped'))).scalars().all()
        self.assertEqual(len(activity),1)

    async def test_metadata_refresh_enables_released_progress_without_future_history(self):
        self.show.tmdb_id=987654319
        await self.db.commit()
        details={'status':'Returning Series','next_episode_to_air':{'season_number':1,'episode_number':2,'air_date':'2999-01-01'},
                 'seasons':[{'season_number':1,'episode_count':2,'name':'Season 1','air_date':'2020-01-01'}]}
        season={'episodes':[{'id':987654310,'episode_number':1,'name':'First','air_date':'2020-01-01','still_path':'/first-still.jpg','overview':'First synopsis'},
                            {'id':987654311,'episode_number':2,'name':'Future','air_date':'2999-01-01'}]}
        with patch('core.settings_store.get_user_tmdb_key',new=AsyncMock(return_value='fixture-key')), \
             patch('core.tmdb.get_show',new=AsyncMock(return_value=details)), \
             patch('core.tmdb.get_season',new=AsyncMock(return_value=season)):
            res=await self.client.post(f'/tracking/title/{self.show.id}/refresh-episodes')
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json()['episodes'],2)
        first=(await self.db.execute(select(Media).where(Media.tmdb_id==987654310))).scalar_one()
        self.assertEqual(first.poster_path,'/first-still.jpg')
        self.assertEqual(first.overview,'First synopsis')
        res=await self.save(self.show,status='completed')
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json()['progress'],1)
        result=(await self.client.get(f'/tracking/profile/{self.owner.username}/series')).json()['entries'][0]
        self.assertEqual(result['season_position'],'S1E1')
        self.assertEqual(result['latest_released_position'],'S1E1')
        self.assertEqual(result['next_episode_to_air'],{'season_number':1,'episode_number':2,'air_date':'2999-01-01'})
        self.assertTrue(result['currently_airing'])
        self.assertEqual(result['next_release_date'], '2999-01-01')
        rows=(await self.db.execute(select(Media).join(WatchEvent,WatchEvent.media_id==Media.id).where(WatchEvent.user_id==self.owner.id))).scalars().all()
        self.assertEqual([row.tmdb_id for row in rows],[987654310])
        # A newly released episode appears as unwatched without moving the
        # completed entry back into Watching.
        future=(await self.db.execute(select(Media).where(Media.tmdb_id==987654311))).scalar_one()
        future.release_date=date.today().isoformat()
        await self.db.commit()
        result=(await self.client.get(f'/tracking/profile/{self.owner.username}/series')).json()['entries'][0]
        self.assertEqual(result['status'],'completed')
        self.assertEqual(result['new_seasons'],0)
        self.assertEqual(result['new_episodes'],1)
        # Progress responses use the same classification as a fresh profile read.
        result=(await self.save(self.show,progress=1)).json()
        self.assertEqual(result['new_seasons'],0)
        self.assertEqual(result['new_episodes'],1)
        future.season_number=2
        await self.db.commit()
        res=await self.client.get(f'/tracking/profile/{self.owner.username}/series')
        result=res.json()['entries'][0]
        self.assertEqual(result['status'],'completed')
        self.assertEqual(result['progress'],1)
        self.assertEqual(result['released_episodes'],2)
        self.assertEqual(result['season_position'],'S1E1')
        self.assertEqual(result['new_seasons'],1)
        self.assertEqual(result['new_episodes'],0)
        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.show.id))).scalar_one()
        entry.progress=8
        await self.db.commit()
        res=await self.save(self.show,progress=2)
        self.assertEqual(res.status_code,200,res.text)
        result=(await self.client.get(f'/tracking/profile/{self.owner.username}/series')).json()['entries'][0]
        self.assertEqual(result['season_position'],'S2E2')
        res=await self.save(self.show,status='watching')
        self.assertEqual(res.status_code,200,res.text)
        result=(await self.client.get(f'/tracking/profile/{self.owner.username}/series')).json()['entries'][0]
        self.assertEqual(result['new_seasons'],0)

    async def test_existing_refresh_discovers_tvdb_id_and_gates_progress_at_airtime(self):
        from core.episode_release import EpisodeRelease
        from core.tracking_metadata import refresh_tracked_catalogues

        self.show.tmdb_id = 987654319
        await self.db.commit()
        details = {'status': 'Returning Series', 'seasons': [
            {'season_number': 1, 'episode_count': 2, 'air_date': '2020-01-01'}]}
        season = {'episodes': [
            {'id': 987654310, 'episode_number': 1, 'name': 'Previous', 'air_date': '2020-01-01'},
            {'id': 987654311, 'episode_number': 2, 'name': 'New', 'air_date': '2026-11-19'}]}
        original_init = EpisodeRelease.__init__
        now = datetime(2026, 11, 20, 2, 59, 59, tzinfo=timezone.utc)

        def fixed_clock(instance, schedule=None, *, today=None, now=None):
            original_init(instance, schedule, today=date(2026, 11, 20), now=clock_now)

        clock_now = now
        with (patch('core.settings_store.get_user_tmdb_key', AsyncMock(return_value='fixture-tmdb')),
              patch('core.settings_store.get_user_tvdb_key', AsyncMock(return_value='fixture-tvdb')),
              patch('core.tmdb.get_show', AsyncMock(return_value=details)),
              patch('core.tmdb.get_season', AsyncMock(return_value=season)),
              patch('core.tvdb.get_series_airtime', AsyncMock(return_value={
                  'originalCountry': 'usa', 'airsTime': '22:00', 'airsDays': {'thursday': True}})) as fetch,
              patch.object(EpisodeRelease, '__init__', fixed_clock)):
            refresh = f'/tracking/title/{self.show.id}/refresh-episodes'
            self.assertEqual((await self.client.post(refresh)).status_code, 200)
            fetch.assert_not_called()
            self.assertEqual((await self.save(self.show, status='planning')).status_code, 200)
            await self.db.refresh(self.show)
            details['external_ids'] = {'tvdb_id': 296861}
            cache = {**self.show.tmdb_data, 'external_ids': details['external_ids'],
                     'next_episode_to_air': {'season_number': 1, 'episode_number': 2, 'air_date': '2026-11-19'},
                     'tracking_catalogue_refreshed_at': (clock_now - timedelta(hours=2)).isoformat()}
            cache.pop('tracking_tvdb_airtime_checked')
            self.show.tmdb_data = cache
            await self.db.commit()

            result = await refresh_tracked_catalogues(self.db, 'fixture-tmdb', now=clock_now, tvdb_api_key='fixture-tvdb')
            self.assertEqual(result['refreshed'], 1, result)
            fetch.assert_awaited_once_with(296861, 'fixture-tvdb')
            await self.db.refresh(self.show)
            self.assertEqual(self.show.tvdb_air_schedule['zone'], 'America/New_York')

            path = f'/tracking/title/{self.show.id}/seasons'
            episode = (await self.client.get(path)).json()['seasons'][0]['episodes'][1]
            self.assertEqual(episode['air_at'], '2026-11-20T03:00:00+00:00')
            self.assertFalse(episode['released'])
            progress = await self.save(self.show, status='completed', progress=2)
            self.assertEqual(progress.json()['progress'], 1, progress.text)
            profile = f'/tracking/profile/{self.owner.username}/series'
            before = (await self.client.get(profile)).json()['entries'][0]
            self.assertEqual((before['released_episodes'], before['new_episodes']), (1, 0))
            editor = f'/tracking/entry/{self.show.id}/series-editor'
            editor_before = (await self.client.get(editor)).json()['seasons'][0]
            self.assertEqual((editor_before['total'], editor_before['progress_total']), (2, 1))

            clock_now += timedelta(seconds=1)
            self.assertTrue((await self.client.get(path)).json()['seasons'][0]['episodes'][1]['released'])
            after = (await self.client.get(profile)).json()['entries'][0]
            self.assertEqual((after['released_episodes'], after['new_episodes']), (2, 1))
            editor_after = (await self.client.get(editor)).json()['seasons'][0]
            self.assertEqual((editor_after['total'], len(editor_after['episodes'])), (2, 2))
            progress = await self.save(self.show, progress=2)
            self.assertEqual(progress.json()['progress'], 2, progress.text)

    async def test_incomplete_metadata_does_not_enable_progress(self):
        self.show.tmdb_id=987654318
        await self.db.commit()
        media_id=self.show.id
        with patch('core.settings_store.get_user_tmdb_key',new=AsyncMock(return_value='fixture-key')), \
             patch('core.tmdb.get_show',new=AsyncMock(return_value={'seasons':[{'season_number':1,'episode_count':2}]})), \
             patch('core.tmdb.get_season',new=AsyncMock(return_value={'episodes':[]})):
            res=await self.client.post(f'/tracking/title/{media_id}/refresh-episodes')
        self.assertEqual(res.status_code,409,res.text)
        await self.db.refresh(self.show);await self.db.refresh(self.owner)
        self.assertNotIn('tracking_catalogue_refreshed_at',self.show.tmdb_data or {})
        res=await self.save(self.show,progress=1)
        self.assertEqual(res.status_code,409,res.text)

    async def test_tvdb_native_refresh_preserves_original_episode_positions(self):
        self.show.tvdb_id = 7654321
        canonical = Show(title='Fixture Show', tvdb_id=7654321, canonical_source='tvdb')
        self.db.add(canonical)
        await self.db.commit()
        series = {'id': 7654321, 'name': 'Fixture Show', 'seasons': [
            {'number': 1, 'type': {'type': 'official'}, 'episodeCount': 2},
        ]}
        episodes = [
            {'id': 7101, 'seasonNumber': 1, 'number': 1, 'name': 'One', 'aired': '2020-01-01'},
            {'id': 7102, 'seasonNumber': 1, 'number': 2, 'name': 'Two', 'aired': '2020-01-08'},
        ]
        with patch('core.settings_store.get_user_tmdb_key', new=AsyncMock(return_value=None)), \
             patch('core.settings_store.get_user_tvdb_key', new=AsyncMock(return_value='tvdb-key')), \
             patch('core.tvdb.get_series', new=AsyncMock(return_value=series)), \
             patch('core.tvdb.get_series_episodes', new=AsyncMock(return_value=episodes)):
            response = await self.client.post(f'/tracking/title/{self.show.id}/refresh-episodes')
        self.assertEqual(response.status_code, 200, response.text)
        rows = (await self.db.execute(select(Media).where(
            Media.show_id == canonical.id, Media.media_type == MediaType.episode,
        ).order_by(Media.episode_number))).scalars().all()
        self.assertEqual([(row.tvdb_id, row.season_number, row.episode_number) for row in rows], [
            (7101, 1, 1), (7102, 1, 2),
        ])
        response = await self.save(self.show, status='completed')
        self.assertEqual(response.status_code, 200, response.text)
        result = (await self.client.get(
            f'/tracking/profile/{self.owner.username}/series'
        )).json()['entries'][0]
        self.assertEqual(result['season_position'], 'S1E2')

        rows[0].season_number = 2
        await self.db.commit()
        with patch('core.settings_store.get_user_tmdb_key', new=AsyncMock(return_value=None)), \
             patch('core.settings_store.get_user_tvdb_key', new=AsyncMock(return_value='tvdb-key')), \
             patch('core.tvdb.get_series', new=AsyncMock(return_value=series)), \
             patch('core.tvdb.get_series_episodes', new=AsyncMock(return_value=episodes)):
            reconciled = await self.client.post(f'/tracking/title/{self.show.id}/refresh-episodes')
        self.assertEqual(reconciled.status_code, 200, reconciled.text)
        refreshed = (await self.db.execute(select(Media).where(
            Media.show_id == canonical.id, Media.media_type == MediaType.episode,
        ).order_by(Media.season_number, Media.episode_number))).scalars().all()
        self.assertEqual([(row.tvdb_id, row.season_number, row.episode_number) for row in refreshed], [
            (7101, 1, 1), (7102, 1, 2),
        ])
        result = (await self.client.get(
            f'/tracking/profile/{self.owner.username}/series'
        )).json()['entries'][0]
        self.assertEqual(result['season_position'], 'S1E2')

    async def test_stream_push_requires_review_and_blocks_unresolved_conflicts(self):
        from core.tracking_snapshot import require_stream_reconciliation
        from fastapi import HTTPException
        conn=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Fixture',url='https://example.test',token='fixture')
        self.db.add(conn);await self.db.commit()
        with self.assertRaises(HTTPException) as error:
            await require_stream_reconciliation(self.db,conn)
        self.assertEqual(error.exception.status_code,409)
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=False,snapshot={})
        self.db.add(baseline);await self.db.commit()
        with self.assertRaises(HTTPException):await require_stream_reconciliation(self.db,conn)
        baseline.approved=True;await self.db.commit()
        await require_stream_reconciliation(self.db,conn)
        review=SyncReview(user_id=self.owner.id,connection_id=conn.id,media_id=self.movie.id,kind='conflict',state='pending',message='Fixture conflict')
        self.db.add(review);await self.db.commit()
        with self.assertRaises(HTTPException):await require_stream_reconciliation(self.db,conn)
        review.state='confirmed';await self.db.commit()
        await require_stream_reconciliation(self.db,conn)

    async def test_stremio_pull_only_connection_detects_removal_after_first_import(self):
        from core.tracking_snapshot import observe_stream_snapshot

        self.movie.tmdb_id = 987654302
        await self.save(self.movie, status='watching')
        conn = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Pull only',
            url='https://example.test', token='fixture', sync_playback=True,
            push_playback=False)
        self.db.add(conn)
        await self.db.commit()
        row = {'content_id': 'tt-pull-only', 'content_type': 'movie',
               'position': 30, 'duration': 100}
        await observe_stream_snapshot(self.db, conn, [], [], [row],
            {'tt-pull-only': self.movie.tmdb_id})
        baseline = await self.db.get(StreamBaseline, conn.id)
        baseline.approved = True
        await self.db.commit()
        await observe_stream_snapshot(self.db, conn, [], [], [],
            {'tt-pull-only': self.movie.tmdb_id})
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(entry.status, 'dropped')
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.connection_id == conn.id,
            SyncReview.kind == 'playback_removed',
        ))).scalars().all()
        self.assertEqual([(review.state, review.proposed_status) for review in reviews], [('pending', 'dropped')])

    async def test_new_pull_only_connection_preserves_local_continue_watching(self):

        from models.playback_progress import PlaybackProgress

        self.movie.tmdb_id = 987654303
        progress = PlaybackProgress(user_id=self.owner.id, media_id=self.movie.id,
            progress_percent=0.8, progress_seconds=80,
            updated_at=datetime.now(timezone.utc).replace(tzinfo=None))
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Pull only',
            url='https://example.test', token='fixture', sync_playback=True,
            push_playback=False)
        self.db.add_all([progress, conn])
        await self.db.commit()
        stale = {'content_id': 'tt-stale-progress', 'content_type': 'movie',
                 'position': 20_000, 'duration': 100_000}
        await server_sync._apply_nuvio_progress(self.db, self.owner.id, [stale], {},
            {'tt-stale-progress': self.movie.tmdb_id}, conn)
        await self.db.refresh(progress)
        self.assertEqual((progress.progress_percent, progress.progress_seconds), (0.8, 80))
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=conn.id,
            approved=True, snapshot={'records': {'progress': [
                {**stale, 'position': 10_000},
            ]}}))
        await self.db.commit()
        await server_sync._apply_nuvio_progress(self.db, self.owner.id, [stale], {},
            {'tt-stale-progress': self.movie.tmdb_id}, conn)
        await self.db.refresh(progress)
        self.assertEqual((progress.progress_percent, progress.progress_seconds), (0.8, 80))

    async def test_media_server_first_import_requires_approval(self):
        from core.media_server_reconciliation import record_media_server_import
        from core.tracking_snapshot import require_stream_reconciliation
        from fastapi import HTTPException

        conn = MediaServerConnection(
            user_id=self.owner.id, type='jellyfin', name='Fixture Jellyfin',
            url='https://example.test', token='fixture', push_watched=True,
        )
        self.db.add(conn)
        await self.db.commit()
        self.assertFalse(await record_media_server_import(
            self.db, conn, {'movies': 1, 'errors': 1}, complete=False,
        ))
        self.assertIsNone(await self.db.get(StreamBaseline, conn.id))
        self.assertFalse(await record_media_server_import(
            self.db, conn, {'movies': 1, 'errors': 0}, complete=True,
        ))
        await self.db.commit()
        with self.assertRaises(HTTPException):
            await require_stream_reconciliation(self.db, conn)
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.connection_id == conn.id, SyncReview.kind == 'initial_import',
        ))).scalars().all()
        self.assertEqual(len(reviews), 1)
        response = await self.client.post(
            f'/tracking/recent-events/{reviews[0].id}', json={'action': 'confirm'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        await require_stream_reconciliation(self.db, conn)
        self.assertTrue(await record_media_server_import(
            self.db, conn, {'movies': 2, 'errors': 0}, complete=True,
        ))
        await self.db.commit()
        self.assertEqual(len((await self.db.execute(select(SyncReview).where(
            SyncReview.connection_id == conn.id, SyncReview.kind == 'initial_import',
        ))).scalars().all()), 1)

    async def test_approved_media_server_exports_only_accepted_watch_change(self):
        from core.media_server_reconciliation import reconcile_media_server_pull
        from core.tracking_snapshot import require_stream_reconciliation

        conn = MediaServerConnection(
            user_id=self.owner.id, type='jellyfin', name='Fixture Jellyfin',
            url='https://example.test', token='fixture',
        )
        self.db.add(conn)
        await self.db.commit()
        await self.save(self.movie, status='planning')
        self.db.add(StreamBaseline(
            user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot={'kind': 'media_server'},
            observed_at=datetime.now() - timedelta(days=1),
        ))
        watched_at = datetime.now() + timedelta(days=1)
        self.db.add(WatchEvent(
            user_id=self.owner.id, media_id=self.movie.id,
            watched_at=watched_at, completed=True,
        ))
        await self.db.commit()
        stats = {'movies': 1, 'errors': 0}
        accepted, ratings = await reconcile_media_server_pull(
            self.db, conn, stats, {self.movie.id}, {}, complete=True,
        )
        self.assertEqual(accepted, {self.movie.id})
        self.assertEqual(ratings, {})
        self.assertEqual(stats['tracking_updates'], 1)

        # A later undated observation cannot overrule the explicit local edit.
        await self.save(self.movie, status='dropped')
        self.db.add(WatchEvent(
            user_id=self.owner.id, media_id=self.movie.id,
            watched_at=None, completed=True,
            created_at=datetime.now() + timedelta(seconds=2),
        ))
        await self.db.commit()
        rejected, ratings = await reconcile_media_server_pull(
            self.db, conn, {'movies': 1, 'errors': 0}, {self.movie.id}, {},
            complete=True,
        )
        self.assertEqual(rejected, set())
        self.assertEqual(ratings, {})
        conflicts = (await self.db.execute(select(SyncReview).where(
            SyncReview.connection_id == conn.id, SyncReview.kind == 'conflict',
            SyncReview.state == 'pending',
        ))).scalars().all()
        self.assertEqual(conflicts, [])
        await require_stream_reconciliation(self.db, conn)

    async def test_media_server_rating_uses_source_baseline_and_preserves_local_edit(self):
        from core.media_server_reconciliation import reconcile_media_server_pull

        conn = MediaServerConnection(
            user_id=self.owner.id, type='emby', name='Fixture Emby',
            url='https://example.test', token='fixture',
        )
        self.db.add(conn)
        await self.db.commit()
        await self.save(self.movie, status='planning', manual_score=8)
        row = (await self.db.execute(select(Rating).where(
            Rating.user_id == self.owner.id, Rating.media_id == self.movie.id,
        ))).scalar_one()
        row.rated_at = datetime.now() - timedelta(days=2)
        self.db.add(StreamBaseline(
            user_id=self.owner.id, connection_id=conn.id, approved=True,
            observed_at=datetime.now() - timedelta(days=1),
            snapshot={'kind': 'media_server', 'ratings': {f'{self.movie.id}:': 8}},
        ))
        await self.db.commit()

        watched, ratings = await reconcile_media_server_pull(
            self.db, conn, {'movies': 1, 'errors': 0}, set(),
            {(self.movie.id, None): 9}, complete=True,
        )
        self.assertEqual(watched, set())
        self.assertEqual(ratings, {(self.movie.id, None): 9})
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(entry.manual_score, 9)

        await self.save(self.movie, manual_score=7)
        watched, ratings = await reconcile_media_server_pull(
            self.db, conn, {'movies': 1, 'errors': 0}, set(),
            {(self.movie.id, None): 9}, complete=True,
        )
        self.assertEqual(ratings, {})
        await self.db.refresh(entry)
        self.assertEqual(entry.manual_score, 7)
        watched, ratings = await reconcile_media_server_pull(
            self.db, conn, {'movies': 1, 'errors': 0}, set(),
            {(self.movie.id, None): 10}, complete=True,
        )
        self.assertEqual(ratings, {})
        await self.db.refresh(entry)
        self.assertEqual(entry.manual_score, 7)
        conflict = (await self.db.execute(select(SyncReview).where(
            SyncReview.connection_id == conn.id,
            SyncReview.kind == 'rating_conflict',
        ))).scalar_one()
        self.assertEqual(conflict.previous_score, 7)
        self.assertEqual(conflict.proposed_score, 10)

    async def test_first_media_server_rating_does_not_replace_existing_local_score(self):
        from core.media_server_reconciliation import reconcile_media_server_pull

        conn = MediaServerConnection(
            user_id=self.owner.id, type='plex', name='Fixture Plex',
            url='https://example.test', token='fixture',
        )
        self.db.add(conn)
        await self.db.commit()
        await self.save(self.movie, status='planning', manual_score=7)
        watched, ratings = await reconcile_media_server_pull(
            self.db, conn, {'movies': 1, 'errors': 0}, set(),
            {(self.movie.id, None): 9}, complete=True,
        )
        self.assertEqual((watched, ratings), (set(), {}))
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        self.assertEqual(entry.manual_score, 7)
        reviews = (await self.db.execute(select(SyncReview).where(
            SyncReview.connection_id == conn.id,
            SyncReview.state == 'pending',
        ))).scalars().all()
        self.assertEqual({review.kind for review in reviews}, {'initial_import', 'rating_conflict'})

    async def test_completion_threshold_does_not_infer_removal(self):
        from core.tracking_snapshot import observe_stream_snapshot
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture',push_playback=True)
        self.movie.tmdb_id=987654317
        self.db.add(conn);await self.db.commit()
        await self.save(self.movie,status='watching')
        row={'content_id':'tt-fixture','content_type':'movie','position':30,'duration':100}
        await observe_stream_snapshot(self.db,conn,[],[],[row],{'tt-fixture':self.movie.tmdb_id})
        baseline=await self.db.get(StreamBaseline,conn.id)
        baseline.observed_at=datetime.now()+timedelta(seconds=1)
        await self.db.commit()
        await observe_stream_snapshot(self.db,conn,[],[],[{**row,'position':95}],{'tt-fixture':self.movie.tmdb_id})
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.user_id==self.owner.id))).scalar_one()
        self.assertEqual(entry.status,'completed')
        review=(await self.db.execute(select(SyncReview).where(SyncReview.user_id==self.owner.id,SyncReview.kind=='playback_removed'))).scalars().all()
        self.assertEqual(review,[])

    async def test_established_stream_completion_import_creates_activity_and_rating_prompt_once(self):
        from core.tracking_snapshot import observe_stream_snapshot

        self.movie.title='The Death of Robin Hood'
        self.movie.tmdb_id=987654302
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture')
        self.db.add(conn);await self.db.commit()

        # Establish and approve the connection before the title appears. Initial
        # imports remain quiet; this is a later provider change.
        await observe_stream_snapshot(self.db,conn,[],[],[],{})
        baseline=await self.db.get(StreamBaseline,conn.id)
        baseline.approved=True
        baseline.observed_at=datetime.now()+timedelta(seconds=1)
        await self.db.commit()

        watched_at=datetime.now(timezone.utc).replace(tzinfo=None)
        self.db.add(WatchEvent(user_id=self.owner.id,media_id=self.movie.id,completed=True,watched_at=watched_at))
        await self.db.commit()
        row={'content_id':'tt-death-robin-hood','content_type':'movie'}
        snapshot_args=([],[row],[],{'tt-death-robin-hood':self.movie.tmdb_id})

        await observe_stream_snapshot(self.db,conn,*snapshot_args)
        await observe_stream_snapshot(self.db,conn,*snapshot_args)

        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one()
        prompts=(await self.db.execute(select(SyncReview).where(
            SyncReview.user_id==self.owner.id,SyncReview.media_id==self.movie.id,
            SyncReview.kind=='rating_needed',SyncReview.dismissed_at.is_(None)))).scalars().all()
        activity=(await self.db.execute(select(TrackingActivity).where(
            TrackingActivity.user_id==self.owner.id,TrackingActivity.media_id==self.movie.id))).scalars().all()
        self.assertEqual(entry.status,'completed')
        self.assertEqual(len(prompts),1)
        self.assertEqual(prompts[0].provider,'stremio')
        self.assertEqual(len(activity),1)
        self.assertEqual(activity[0].status,'completed')
        self.assertTrue(activity[0].payload['status_changed'])

    async def test_first_import_preserves_conflicting_local_status(self):
        from core.tracking_snapshot import observe_stream_snapshot, require_stream_reconciliation
        from fastapi import HTTPException
        conn=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Fixture',url='https://example.test',token='fixture')
        self.movie.tmdb_id=987654316
        self.db.add(conn);await self.db.commit()
        await self.save(self.movie,status='paused')
        row={'content_id':'tt-conflict','content_type':'movie','position':30,'duration':100}
        await observe_stream_snapshot(self.db,conn,[],[],[row],{'tt-conflict':self.movie.tmdb_id})
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.user_id==self.owner.id))).scalar_one()
        self.assertEqual(entry.status,'paused')
        review=(await self.db.execute(select(SyncReview).where(SyncReview.user_id==self.owner.id,SyncReview.kind=='conflict'))).scalar_one()
        self.assertEqual(review.proposed_status,'watching')
        baseline=await self.db.get(StreamBaseline,conn.id)
        baseline.approved=True;await self.db.commit()
        with self.assertRaises(HTTPException):await require_stream_reconciliation(self.db,conn)

    async def test_first_stremio_watch_history_does_not_propose_dropped_as_watching(self):
        from core.tracking_snapshot import observe_stream_snapshot

        self.show.tmdb_id = 987654304
        await self.save(self.show, status='dropped')
        conn = MediaServerConnection(user_id=self.owner.id, type='stremio',
            name='Fresh Stremio', url='https://example.test', token='fixture',
            sync_watched=True, sync_playback=True, push_watched=True,
            push_playback=True)
        self.db.add(conn)
        await self.db.commit()
        watched_row = {'content_id': 'tt-old-history', 'content_type': 'series',
            'season': 1, 'episode': 1, 'watched_at': None}
        await observe_stream_snapshot(self.db, conn, [], [watched_row], [],
            {'tt-old-history': self.show.tmdb_id})
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.show.id,
        ))).scalar_one()
        self.assertEqual(entry.status, 'dropped')
        conflicts = (await self.db.execute(select(SyncReview).where(
            SyncReview.connection_id == conn.id, SyncReview.kind == 'conflict',
        ))).scalars().all()
        self.assertEqual(conflicts, [])

    async def test_empty_first_connection_cannot_override_or_fan_out_local_status(self):
        from core.tracking_snapshot import observe_stream_snapshot, require_stream_reconciliation
        from models.tracking import StreamAction
        from fastapi import HTTPException

        self.movie.tmdb_id=987654301
        await self.save(self.movie,status='watching')
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fresh empty account',
            url='https://example.test',token='fixture',push_playback=True)
        self.db.add(conn);await self.db.commit()

        await observe_stream_snapshot(self.db,conn,[],[],[],{})

        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one()
        baseline=await self.db.get(StreamBaseline,conn.id)
        actions=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id))).scalars().all()
        self.assertEqual(entry.status,'watching')
        self.assertEqual(entry.status_source,'local')
        self.assertFalse(baseline.approved)
        self.assertEqual(actions,[])
        with self.assertRaises(HTTPException):await require_stream_reconciliation(self.db,conn)

    async def test_explicit_local_pause_queues_playback_removal_for_every_stream_account(self):
        from models.tracking import StreamAction

        self.movie.tmdb_id=987654302
        await self.save(self.movie,status='watching')
        connections=[]
        for index,kind in enumerate(('stremio','nuvio'),start=1):
            conn=MediaServerConnection(user_id=self.owner.id,type=kind,name=f'{kind} fixture',
                url='https://example.test',token='fixture',server_user_id='1',push_playback=True)
            self.db.add(conn);connections.append(conn)
        await self.db.flush()
        for index,conn in enumerate(connections,start=1):
            key=f'tt-local-{index}'
            record={'content_id':key,'content_type':'movie','position':30,'duration':100}
            self.db.add(StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
                snapshot={'progress':{key:record},'mappings':{key:self.movie.tmdb_id},'library':[]}))
        await self.db.commit()

        result=await self.save(self.movie,status='paused')
        self.assertEqual(result.status_code,200,result.text)

        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one()
        actions=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.action=='dismiss'))).scalars().all()
        self.assertEqual(entry.status_source,'local')
        self.assertIsNotNone(entry.status_changed_at)
        self.assertEqual({action.connection_id for action in actions},{conn.id for conn in connections})

    async def test_non_status_local_edit_does_not_rewrite_status_provenance(self):
        await self.save(self.movie,status='paused')
        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one()
        changed_at=entry.status_changed_at

        result=await self.save(self.movie,notes='Private note')
        self.assertEqual(result.status_code,200,result.text)
        await self.db.refresh(entry)
        self.assertEqual(entry.status_source,'local')
        self.assertEqual(entry.status_changed_at,changed_at)

    async def test_incremental_snapshot_preserves_untouched_titles(self):
        from core.tracking_snapshot import observe_stream_snapshot
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture',push_playback=True)
        self.movie.tmdb_id=987654315
        self.db.add(conn);await self.db.commit()
        await self.save(self.movie,status='watching')
        row={'content_id':'tt-keep','content_type':'movie','position':30,'duration':100}
        await observe_stream_snapshot(self.db,conn,[],[],[row],{'tt-keep':self.movie.tmdb_id})
        await observe_stream_snapshot(self.db,conn,[],[],[],{},complete=False,touched={'tt-other'})
        baseline=await self.db.get(StreamBaseline,conn.id)
        self.assertIn('tt-keep',baseline.snapshot['progress'])
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.user_id==self.owner.id))).scalar_one()
        self.assertEqual(entry.status,'watching')
        baseline.observed_at=datetime.now()+timedelta(seconds=1)
        await self.db.commit()
        await observe_stream_snapshot(self.db,conn,[],[],[],{},complete=False,touched={'tt-keep'})
        self.assertEqual(entry.status,'dropped')
        self.assertNotIn('tt-keep',baseline.snapshot['progress'])

    async def test_queued_dismissal_waits_for_approval_retries_and_acknowledges(self):
        from core.stream_actions import queue_dismissals, dispatch_stream_actions
        from models.tracking import StreamAction
        self.movie.tmdb_id=987654314
        source=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Source',url='https://example.test',token='fixture')
        target=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Target',url='https://example.test',token='fixture',push_playback=True)
        self.db.add_all([source,target]);await self.db.commit()
        await self.save(self.movie,status='dropped')
        record={'content_id':'tt-target','content_type':'movie','position':30,'duration':100}
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=target.id,approved=False,
            snapshot={'progress':{'tt-target':record},'mappings':{'tt-target':self.movie.tmdb_id},'library':['tt-target']})
        self.db.add(baseline);await self.db.commit()
        await queue_dismissals(self.db,source,self.movie)
        await queue_dismissals(self.db,source,self.movie)
        await self.db.commit()
        actions=(await self.db.execute(select(StreamAction).where(StreamAction.user_id==self.owner.id))).scalars().all()
        self.assertEqual(len(actions),1)
        action=actions[0]
        with patch('core.stream_actions.dismiss_stremio',AsyncMock()) as write:
            await dispatch_stream_actions(self.db,self.owner.id)
            write.assert_not_awaited()
        self.assertEqual(action.state,'pending')
        baseline.approved=True;await self.db.commit()
        with patch('core.stream_actions.dismiss_stremio',AsyncMock(side_effect=TimeoutError('sensitive response'))):
            await dispatch_stream_actions(self.db,self.owner.id)
        self.assertEqual(action.state,'pending')
        self.assertEqual(action.last_error,'TimeoutError')
        with patch('core.stream_actions.dismiss_stremio',AsyncMock()) as write:
            await dispatch_stream_actions(self.db,self.owner.id)
            await dispatch_stream_actions(self.db,self.owner.id)
            write.assert_awaited_once()
        self.assertEqual(action.state,'applied')
        self.assertEqual(action.attempts,2)
        self.assertEqual(action.payload,{})
        self.assertEqual(baseline.snapshot['progress'],{})
        self.assertEqual(baseline.snapshot['library'],['tt-target'])

    async def test_ordered_resume_delta_coalesces_for_an_eligible_peer(self):
        from core.tracking_snapshot import observe_stream_snapshot
        from core.stream_actions import dispatch_stream_actions

        self.movie.tmdb_id=987654319
        self.movie.imdb_id='tt-source-resume'
        await self.save(self.movie,status='watching')
        source=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Source',
            url='https://example.test',token='source',push_playback=True)
        target=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Target',
            url='https://example.test',token='target',push_playback=True)
        self.db.add_all([source,target]);await self.db.flush()
        target_record={'content_id':'tt-target-resume','content_type':'movie','position':10,'duration':100}
        self.db.add(StreamBaseline(user_id=self.owner.id,connection_id=target.id,approved=True,
            snapshot={'progress':{'tt-target-resume':target_record},
                'mappings':{'tt-target-resume':self.movie.tmdb_id},'library':[]}))
        await self.db.commit()
        await observe_stream_snapshot(self.db,source,[],[],[],{})
        source_baseline=await self.db.get(StreamBaseline,source.id)
        base=datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(seconds=2)
        source_baseline.approved=True
        source_baseline.observed_at=base-timedelta(minutes=10)
        await self.db.commit()

        first={'content_id':'tt-source-resume','content_type':'movie','position':70,'duration':100,
            'modified_at':base.isoformat()+'Z','last_watched':1700000000000}
        await observe_stream_snapshot(self.db,source,[],[],[first],{'tt-source-resume':self.movie.tmdb_id})
        actions=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.action=='upsert'))).scalars().all()
        self.assertEqual(len(actions),1)
        self.assertEqual(actions[0].connection_id,target.id)
        self.assertEqual(actions[0].payload['content_id'],'tt-target-resume')
        self.assertEqual(actions[0].payload['position'],70)
        self.assertEqual(provider_changed_at({'updated_at':actions[0].payload['observed_at']}),milliseconds(base))

        # A trustworthy newer correction may move the position backwards and
        # replaces the still-pending destination write instead of duplicating it.
        corrected={**first,'position':25,'modified_at':(base+timedelta(minutes=5)).isoformat()+'Z'}
        await observe_stream_snapshot(self.db,source,[],[],[corrected],{'tt-source-resume':self.movie.tmdb_id})
        await self.db.refresh(actions[0])
        self.assertEqual(actions[0].payload['position'],25)
        self.assertEqual(len((await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.action=='upsert'))).scalars().all()),1)

        with patch('core.stream_actions.push_stremio_progress',AsyncMock()) as write:
            await dispatch_stream_actions(self.db,self.owner.id)
            await dispatch_stream_actions(self.db,self.owner.id)
            write.assert_awaited_once()
        self.assertEqual(actions[0].state,'applied')
        target_baseline=await self.db.get(StreamBaseline,target.id)
        self.assertEqual(target_baseline.snapshot['progress']['tt-target-resume']['position'],25)
        self.assertIn('tt-target-resume',target_baseline.snapshot['outbound'])

        # The matching destination pull acknowledges our write and must not
        # fan the same value back to the original source connection.
        echoed={**corrected,'content_id':'tt-target-resume','modified_at':(base+timedelta(minutes=6)).isoformat()+'Z'}
        await observe_stream_snapshot(self.db,target,[],[],[echoed],{'tt-target-resume':self.movie.tmdb_id})
        self.assertNotIn('tt-target-resume',target_baseline.snapshot['outbound'])
        pending=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.state=='pending',
            StreamAction.action=='upsert'))).scalars().all()
        self.assertEqual(pending,[])

    async def test_newer_cross_provider_resume_can_move_backward_and_stale_delta_cannot_fan_out(self):
        from core.tracking_snapshot import observe_stream_snapshot

        self.movie.tmdb_id=987654320
        await self.save(self.movie,status='watching')
        source_a=MediaServerConnection(user_id=self.owner.id,type='stremio',name='A',
            url='https://example.test',token='a',push_playback=True)
        source_b=MediaServerConnection(user_id=self.owner.id,type='stremio',name='B',
            url='https://example.test',token='b',push_playback=True)
        self.db.add_all([source_a,source_b]);await self.db.commit()
        await observe_stream_snapshot(self.db,source_a,[],[],[],{})
        await observe_stream_snapshot(self.db,source_b,[],[],[],{})
        baseline_a=await self.db.get(StreamBaseline,source_a.id)
        baseline_b=await self.db.get(StreamBaseline,source_b.id)
        base=datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(seconds=2)
        for baseline,key in ((baseline_a,'tt-a'),(baseline_b,'tt-b')):
            baseline.approved=True
            baseline.observed_at=base-timedelta(minutes=10)
            baseline.snapshot={**baseline.snapshot,'mappings':{key:self.movie.tmdb_id},
                'progress':{key:{'content_id':key,'content_type':'movie','position':10,'duration':100}}}
        await self.db.commit()

        first={'content_id':'tt-a','content_type':'movie','position':80,'duration':100,
            'modified_at':base.isoformat()+'Z'}
        await observe_stream_snapshot(self.db,source_a,[],[],[first],{'tt-a':self.movie.tmdb_id})
        await self.db.execute(delete(StreamAction).where(StreamAction.user_id==self.owner.id))
        await self.db.commit()

        # The newer B observation is authoritative even though its playback
        # position is lower than A's previous value.
        correction={'content_id':'tt-b','content_type':'movie','position':20,'duration':100,
            'modified_at':(base+timedelta(minutes=1)).isoformat()+'Z'}
        await observe_stream_snapshot(self.db,source_b,[],[],[correction],{'tt-b':self.movie.tmdb_id})
        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one()
        self.assertEqual(entry.status_source,f'stremio:{source_b.id}')
        self.assertEqual(entry.status_changed_at,milliseconds(base+timedelta(minutes=1)))
        actions=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.state=='pending',
            StreamAction.action=='upsert'))).scalars().all()
        self.assertEqual([(action.connection_id,action.payload['position']) for action in actions],[(source_a.id,20)])

        await self.db.execute(delete(StreamAction).where(StreamAction.user_id==self.owner.id))
        await self.db.commit()
        simultaneous={**first,'position':85,
            'modified_at':(base+timedelta(minutes=1)).isoformat()+'Z'}
        await observe_stream_snapshot(self.db,source_a,[],[],[simultaneous],{'tt-a':self.movie.tmdb_id})
        await self.db.refresh(entry)
        self.assertEqual(entry.status_source,f'stremio:{source_a.id}')
        simultaneous_actions=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.state=='pending',
            StreamAction.action=='upsert'))).scalars().all()
        self.assertEqual([(action.connection_id,action.payload['position']) for action in simultaneous_actions],[(source_b.id,85)])

        await self.db.execute(delete(StreamAction).where(StreamAction.user_id==self.owner.id))
        await self.db.commit()
        stale={**first,'position':15,'modified_at':(base+timedelta(seconds=30)).isoformat()+'Z'}
        await observe_stream_snapshot(self.db,source_a,[],[],[stale],{'tt-a':self.movie.tmdb_id})
        await self.db.refresh(entry)
        self.assertEqual(entry.status_source,f'stremio:{source_a.id}')
        self.assertEqual((await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.state=='pending',
            StreamAction.action=='upsert'))).scalars().all(),[])

    async def test_same_source_timestamp_accepts_playback_and_retires_noop_review(self):
        from core.tracking_snapshot import observe_stream_snapshot
        await self.save(self.movie,status='watching')
        self.movie.tmdb_id=987654390
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Stremio',url='https://example.test',token='fixture')
        self.db.add(conn);await self.db.flush()
        base=datetime.now(timezone.utc).replace(tzinfo=None)
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.media_id==self.movie.id))).scalar_one()
        entry.status_source=f'stremio:{conn.id}'
        entry.status_changed_at=base
        old={'content_id':'tt-tie','content_type':'movie','position':10,'duration':100}
        self.db.add(StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            observed_at=base-timedelta(minutes=1),snapshot={'progress':{'tt-tie':old},'mappings':{'tt-tie':self.movie.tmdb_id},'library':[]}))
        review=SyncReview(user_id=self.owner.id,media_id=self.movie.id,connection_id=conn.id,kind='conflict',
            previous_status='watching',proposed_status='watching',message='Stremio: playback timing cannot be ordered')
        self.db.add(review);await self.db.commit()
        row={**old,'position':95,'modified_at':base.isoformat()+'Z'}
        await observe_stream_snapshot(self.db,conn,[],[],[row],{'tt-tie':self.movie.tmdb_id})
        self.assertEqual(entry.status,'completed')
        self.assertEqual(entry.progress,1)
        self.assertEqual(review.state,'corrected')
        self.assertIsNotNone(review.dismissed_at)
        pending=(await self.db.execute(select(SyncReview).where(SyncReview.media_id==self.movie.id,SyncReview.kind=='conflict',SyncReview.state=='pending'))).scalars().all()
        self.assertEqual(pending,[])

    async def test_unordered_status_agreement_is_quiet_but_real_conflict_has_details(self):
        from core.tracking_snapshot import observe_stream_snapshot
        await self.save(self.movie,status='watching')
        self.movie.tmdb_id=987654391
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Stremio',url='https://example.test',token='fixture')
        self.db.add(conn);await self.db.flush()
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.media_id==self.movie.id))).scalar_one()
        base=datetime.now(timezone.utc).replace(tzinfo=None)
        entry.status_source='local';entry.status_changed_at=base
        old={'content_id':'tt-uncertain','content_type':'movie','position':10,'duration':100}
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            observed_at=base-timedelta(minutes=1),snapshot={'progress':{'tt-uncertain':old},'mappings':{'tt-uncertain':self.movie.tmdb_id},'library':[]})
        self.db.add(baseline);await self.db.commit()
        await observe_stream_snapshot(self.db,conn,[],[],[{**old,'position':20}],{'tt-uncertain':self.movie.tmdb_id})
        self.assertEqual(entry.status_source,'local')
        self.assertEqual(entry.status_changed_at,milliseconds(base))
        self.assertEqual((await self.db.execute(select(SyncReview).where(SyncReview.media_id==self.movie.id,SyncReview.kind=='conflict'))).scalars().all(),[])
        entry.status='paused';baseline.observed_at=base-timedelta(minutes=1)
        await self.db.commit()
        await observe_stream_snapshot(self.db,conn,[],[],[{**old,'position':30}],{'tt-uncertain':self.movie.tmdb_id})
        review=(await self.db.execute(select(SyncReview).where(SyncReview.media_id==self.movie.id,SyncReview.kind=='conflict'))).scalar_one()
        self.assertEqual(entry.status,'paused')
        self.assertEqual((review.previous_status,review.proposed_status),('paused','watching'))
        self.assertEqual(review.payload['changes'],[{'field':'position','previous':20,'proposed':30}])
        self.assertEqual(provider_changed_at({'updated_at':review.payload['local_changed_at']}),milliseconds(base))
        self.assertIsNone(review.payload['provider_changed_at'])

    async def test_watch_event_generated_and_bound_dates_have_millisecond_precision(self):
        from sqlalchemy import update, text
        value=datetime(2026,9,29,12,0,0,931995)
        event=WatchEvent(user_id=self.owner.id,media_id=self.movie.id,completed=True,watched_at=value)
        self.db.add(event);await self.db.commit();await self.db.refresh(event)
        self.assertEqual(event.watched_at,datetime(2026,9,29,12,0,0,931000))
        self.assertEqual(event.created_at.microsecond % 1000,0)
        await self.db.execute(update(WatchEvent).where(WatchEvent.id==event.id).values(watched_at=value))
        await self.db.commit();await self.db.refresh(event)
        self.assertEqual(event.watched_at.microsecond,931000)
        precision=(await self.db.execute(text("SELECT DISTINCT datetime_precision FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=:table AND data_type LIKE 'timestamp%'"), {'table':WatchEvent.__tablename__})).scalars().all()
        self.assertEqual(precision,[3])

    async def test_shared_watch_dates_rank_below_estimates_and_episode_evidence(self):

        self.show.tmdb_id=987654392
        self.show.tmdb_data={'tracking_catalogue_refreshed_at':'2026-01-01'}
        canonical=Show(title='Date hierarchy',tmdb_id=self.show.tmdb_id)
        self.db.add(canonical);await self.db.flush()
        episodes=[Media(title=f'E{i}',media_type=MediaType.episode,show_id=canonical.id,
            season_number=1,episode_number=i,release_date='2020-01-01') for i in range(1,4)]
        self.db.add_all(episodes);await self.db.flush()
        estimate=datetime(2026,1,2,12)
        precise=datetime(2026,1,2,13)
        self.db.add_all([WatchEvent(user_id=self.owner.id,media_id=episodes[0].id,completed=True,
            watched_at=estimate,date_inferred=True),WatchEvent(user_id=self.owner.id,media_id=episodes[1].id,
            completed=True,watched_at=precise)])
        await self.db.commit()
        shared=datetime(2026,1,1,10)
        rows=[{'content_id':'tt-hierarchy','content_type':'series','season':1,'episode':i,
            'watched_at':shared.isoformat(),'date_shared':True} for i in range(1,4)]
        added=await server_sync._apply_nuvio_watch_history(self.db,self.owner.id,rows,{'tt-hierarchy':canonical.id},
            {'tt-hierarchy':self.show.tmdb_id},dedupe_by_media_id_only=True)
        self.assertEqual(added,{episodes[2].id})
        events=(await self.db.execute(select(WatchEvent).where(WatchEvent.user_id==self.owner.id,
            WatchEvent.media_id.in_([e.id for e in episodes])).order_by(WatchEvent.media_id))).scalars().all()
        self.assertEqual([e.watched_at for e in events],[estimate,precise,shared])
        self.assertEqual([e.date_shared for e in events],[False,False,True])
        # A Nuvio echo of the shared timestamp we pushed is still shared.
        await server_sync._apply_nuvio_watch_history(self.db,self.owner.id,[{**rows[2],'date_shared':False}],
            {'tt-hierarchy':canonical.id},{'tt-hierarchy':self.show.tmdb_id},dedupe_by_media_id_only=True)
        self.assertTrue(events[2].date_shared)
        self.assertTrue(events[2].date_inferred)
        exact=datetime(2026,1,2,14,30)
        await server_sync._apply_nuvio_watch_history(self.db,self.owner.id,[{**rows[0],'date_shared':False,'watched_at':exact.isoformat()}],
            {'tt-hierarchy':canonical.id},{'tt-hierarchy':self.show.tmdb_id},dedupe_by_media_id_only=True)
        self.assertEqual(events[0].watched_at,exact)
        self.assertFalse(events[0].date_inferred)
        result=await self.save(self.show,status='watching',progress=3)
        self.assertEqual(result.status_code,200,result.text)
        self.assertFalse(events[2].date_shared)
        self.assertTrue(events[2].date_inferred)
        self.assertGreater(events[2].watched_at,shared)
        self.assertEqual(events[1].watched_at,precise)

    async def test_series_snapshot_makes_one_decision_with_resume_and_history(self):
        from core.tracking_snapshot import observe_stream_snapshot
        from core.status_provenance import mark_status_change
        self.show.tmdb_id=987654393
        canonical=Show(title='Atomic series',tmdb_id=self.show.tmdb_id)
        self.db.add(canonical);await self.db.flush()
        self.db.add_all([Media(title=f'E{i}',media_type=MediaType.episode,show_id=canonical.id,
            season_number=1,episode_number=i,release_date='2020-01-01') for i in range(1,4)])
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Atomic',url='https://example.test',token='fixture')
        self.db.add(conn);await self.db.flush()
        base=datetime.now(timezone.utc).replace(tzinfo=None)
        entry=TrackedEntry(user_id=self.owner.id,media_id=self.show.id,status='watching',progress=0,
            status_source='local',status_changed_at=base-timedelta(minutes=2))
        self.db.add_all([entry,StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            observed_at=base-timedelta(minutes=1),snapshot={'progress':{},'mappings':{'tt-atomic':self.show.tmdb_id}})])
        await self.db.commit()
        resume={'content_id':'tt-atomic','content_type':'series','season':1,'episode':3,'position':1000,
            'duration':100000,'modified_at':base.isoformat()+'Z','last_watched':int(base.replace(tzinfo=timezone.utc).timestamp()*1000)}
        history=[{**resume,'episode':i,'watched_at':resume['last_watched'],'date_shared':True} for i in (1,2)]
        with patch('core.tracking_snapshot.mark_status_change',wraps=mark_status_change) as mark:
            await observe_stream_snapshot(self.db,conn,[],history,[resume],{'tt-atomic':self.show.tmdb_id})
            self.assertEqual(mark.call_count,1)
        self.assertEqual(entry.progress,2)
        self.assertEqual(entry.status_changed_at,milliseconds(base))
        self.assertEqual(entry.status_source,f'stremio:{conn.id}')
        self.assertEqual((await self.db.execute(select(SyncReview).where(SyncReview.connection_id==conn.id,
            SyncReview.kind=='conflict'))).scalars().all(),[])

    async def test_nuvio_fresh_resume_clock_propagates_for_movie_and_show(self):
        from core.tracking_snapshot import observe_stream_snapshot
        base=datetime.now(timezone.utc).replace(tzinfo=None)
        for index,media in enumerate((self.movie,self.show)):
            media.tmdb_id=987654394+index
            source=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Nuvio',url='https://example.test',token='fixture')
            peer=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Peer',url='https://example.test',token='fixture',push_playback=True)
            self.db.add_all([source,peer]);await self.db.flush()
            key=f'tt-clock-{index}'
            old={'content_id':key,'content_type':media.media_type.value,'position':10,'duration':100,
                'last_watched':int((base-timedelta(minutes=2)).replace(tzinfo=timezone.utc).timestamp()*1000)}
            if index:old.update(season=1,episode=1)
            entry=TrackedEntry(user_id=self.owner.id,media_id=media.id,status='watching',progress=0,
                status_source=f'nuvio:{source.id}',status_changed_at=base-timedelta(minutes=2))
            self.db.add(entry)
            for conn in (source,peer):
                self.db.add(StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
                    observed_at=base-timedelta(minutes=1),snapshot={'progress':{key:old},'mappings':{key:media.tmdb_id}}))
            await self.db.commit()
            # Timestamp-only resume updates still reach the peer.
            updated={**old,'last_watched':int(base.replace(tzinfo=timezone.utc).timestamp()*1000)}
            from core.stream_actions import queue_progress_update
            with patch('core.stream_actions.queue_progress_update',wraps=queue_progress_update) as queue:
                await observe_stream_snapshot(self.db,source,[],[],[updated],{key:media.tmdb_id})
                self.assertEqual(queue.call_count,1, f'{media.media_type}: {entry.status_source}, {entry.status_changed_at}')
            action=(await self.db.execute(select(StreamAction).where(StreamAction.connection_id==peer.id,
                StreamAction.action=='upsert'))).scalar_one()
            self.assertEqual(action.payload['last_watched'],updated['last_watched'])
            self.assertEqual(provider_changed_at({'updated_at':action.payload['observed_at']}),datetime.fromtimestamp(updated['last_watched']/1000,timezone.utc).replace(tzinfo=None))
            self.assertEqual(action.payload['position'],10)

    async def test_nuvio_last_watched_alone_does_not_order_resume_fanout(self):
        from core.stream_actions import queue_progress_update

        self.movie.tmdb_id=987654318
        source=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Source',
            url='https://example.test',token='source',server_user_id='1')
        target=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Target',
            url='https://example.test',token='target',push_playback=True)
        self.db.add_all([source,target]);await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id,connection_id=target.id,approved=True,
            snapshot={'mappings':{'tt-target':self.movie.tmdb_id},'progress':{},'library':[]}))
        await self.db.commit()
        await queue_progress_update(self.db,source,self.movie,{
            'content_id':'tt-source','content_type':'movie','position':40,'duration':100,
            'last_watched':1760000000000,
        })
        await self.db.commit()
        actions=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.action=='upsert'))).scalars().all()
        self.assertEqual(actions,[])

    async def test_stremio_resume_push_uses_position_identity_and_ordering(self):
        from core.stream_actions import push_stremio_progress, RemotePlaybackChanged

        remote={'_id':'tt-target','type':'series','_mtime':'2026-01-02T12:00:00Z',
            'state':{'timeOffset':80,'duration':100,'video_id':'tt-target:1:2'}}
        record={'content_id':'tt-target','content_type':'series','season':1,'episode':2,
            'position':20,'duration':100,'observed_at':'2026-01-02T12:05:00Z',
            'last_watched':1760000000000}
        with patch('core.stream_actions.stremio.datastore_put',AsyncMock()) as put:
            async def read_progress(*_args, **_kwargs):
                return [put.await_args.args[1][0]] if put.await_count else [remote]
            with patch('core.stream_actions.stremio.datastore_get',AsyncMock(side_effect=read_progress)):
                await push_stremio_progress('token',record)
        candidate=put.await_args.args[1][0]
        self.assertEqual(candidate['state']['timeOffset'],20)
        self.assertEqual(candidate['state']['duration'],100)
        self.assertEqual(candidate['state']['video_id'],'tt-target:1:2')
        self.assertEqual(candidate['state']['lastWatched'],'2025-10-09T08:53:20Z')

        newer_remote={**remote,'_mtime':'2026-01-02T12:06:00Z'}
        with patch('core.stream_actions.stremio.datastore_get',AsyncMock(return_value=[newer_remote])):
            with self.assertRaises(RemotePlaybackChanged):
                await push_stremio_progress('token',record)


    async def test_series_playback_and_completion_leave_earlier_episodes_unwatched(self):
        from core.tracking_snapshot import observe_stream_snapshot
        self.show.tmdb_id=987654311
        self.show.tmdb_data={'tracking_catalogue_refreshed_at':'fixture'}
        show=Show(title='Cumulative fixture',tmdb_id=self.show.tmdb_id,canonical_source='tmdb')
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture')
        self.db.add_all([show,conn]);await self.db.flush()
        episodes=[]
        for season,number,released in [(0,1,'2020-01-01'),(1,1,'2020-01-01'),(1,2,'2020-01-01'),(2,1,'2020-01-01'),(2,2,'2999-01-01')]:
            episode=Media(title='Episode',media_type=MediaType.episode,show_id=show.id,season_number=season,episode_number=number,release_date=released)
            self.db.add(episode);episodes.append(episode)
        await self.db.commit()
        await self.save(self.show,status='watching')
        await observe_stream_snapshot(self.db,conn,[],[],[],{})
        baseline=await self.db.get(StreamBaseline,conn.id)
        baseline.observed_at=datetime.now()+timedelta(seconds=1);await self.db.commit()
        row={'content_id':'tt-series','content_type':'series','season':2,'episode':1,'position':30,'duration':100}
        await observe_stream_snapshot(self.db,conn,[],[],[row],{'tt-series':self.show.tmdb_id})
        entry=(await self.db.execute(select(TrackedEntry).where(TrackedEntry.user_id==self.owner.id))).scalar_one()
        self.assertEqual((entry.progress, entry.status), (0, 'watching'))
        baseline.observed_at=datetime.now()+timedelta(seconds=1);await self.db.commit()
        await observe_stream_snapshot(self.db,conn,[],[],[{**row,'position':95}],{'tt-series':self.show.tmdb_id})
        self.assertEqual((entry.progress, entry.status), (1, 'watching'))
        watched=set((await self.db.execute(select(WatchEvent.media_id).where(WatchEvent.user_id==self.owner.id))).scalars())
        self.assertEqual(watched, {episodes[3].id})
        activity=(await self.db.execute(select(TrackingActivity).where(
            TrackingActivity.user_id==self.owner.id,TrackingActivity.media_id==self.show.id))).scalars().all()
        self.assertEqual(len(activity),2)
        progress=[row for row in activity if row.payload.get('episodes_watched')]
        statuses=[row for row in activity if row.payload.get('season_status')]
        self.assertEqual(len(progress),1);self.assertEqual(len(statuses),1)
        self.assertEqual(progress[0].payload['episodes_watched'],1)
        self.assertEqual(progress[0].payload['position'],'S2E1')
        self.assertEqual(statuses[0].status,'watching')
        self.assertEqual(statuses[0].payload['season_number'],1)

    async def test_tvdb_native_series_observation_uses_canonical_positions(self):
        from core.tracking_snapshot import observe_stream_snapshot
        self.show.tmdb_id=987654300
        self.show.tvdb_id=7654300
        self.show.tmdb_data={'tracking_catalogue_refreshed_at':'fixture','tracking_catalogue_provider':'tvdb'}
        show=Show(title='TVDB fixture',tmdb_id=self.show.tmdb_id,tvdb_id=self.show.tvdb_id,canonical_source='tvdb')
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture')
        self.db.add_all([show,conn]);await self.db.flush()
        episodes=[]
        for number in (1,2,3):
            episode=Media(title=f'Episode {number}',media_type=MediaType.episode,show_id=show.id,
                tvdb_id=7200+number,season_number=1,episode_number=number,release_date='2020-01-01')
            self.db.add(episode);episodes.append(episode)
        await self.db.commit()
        await self.save(self.show,status='watching')
        await observe_stream_snapshot(self.db,conn,[],[],[],{})
        baseline=await self.db.get(StreamBaseline,conn.id)
        baseline.observed_at=datetime.now()+timedelta(seconds=1);await self.db.commit()
        row={'content_id':'tt-tvdb-series','content_type':'series','season':1,'episode':3,'position':95,'duration':100}
        await observe_stream_snapshot(self.db,conn,[],[],[row],{'tt-tvdb-series':self.show.tmdb_id})
        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.show.id))).scalar_one()
        self.assertEqual(entry.progress,1)
        self.assertEqual(entry.status,'watching')
        watched=set((await self.db.execute(select(WatchEvent.media_id).where(
            WatchEvent.user_id==self.owner.id,WatchEvent.completed.is_(True)))).scalars())
        self.assertEqual(watched, {episodes[-1].id})

    async def test_correcting_to_watching_discards_stale_saved_progress(self):
        from core.stream_actions import dispatch_stream_actions
        self.movie.tmdb_id=987654313
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture',push_playback=True)
        self.db.add(conn);await self.db.commit()
        await self.save(self.movie,status='dropped')
        record={'content_id':'tt-restore','content_type':'movie','position':30,'duration':100}
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            snapshot={'resume':{'tt-restore':record},'mappings':{'tt-restore':self.movie.tmdb_id},'library':[]})
        self.db.add(baseline);await self.db.commit()
        result=await self.save(self.movie,status='watching')
        self.assertEqual(result.status_code,200,result.text)
        with patch('core.stream_actions.dismiss_stremio',AsyncMock()) as write:
            await dispatch_stream_actions(self.db,self.owner.id)
            await dispatch_stream_actions(self.db,self.owner.id)
            write.assert_not_awaited()
        self.assertEqual(baseline.snapshot.get('progress',{}),{})
        self.assertEqual(baseline.snapshot['resume'],{})
        self.assertEqual(baseline.snapshot['library'],[])

    async def test_nuvio_stale_resume_is_not_restored_and_later_removal_is_observed(self):
        from core.stream_actions import dispatch_stream_actions
        from core.tracking_snapshot import observe_stream_snapshot
        from models.tracking import StreamAction

        self.movie.tmdb_id=987654296
        key='tt-nuvio-restore'
        record={'content_id':key,'content_type':'movie','position':30,'duration':100}
        conn=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Nuvio fixture',
            url='https://example.test',token='fixture',server_user_id='1',push_playback=True)
        self.db.add(conn);await self.db.flush()
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            snapshot={'library':[],'progress':{},'resume':{key:record},
                'mappings':{key:self.movie.tmdb_id},'watched':[],'outbound':{}})
        self.db.add(baseline);await self.db.commit()

        await self.save(self.movie,status='dropped')
        await self.save(self.movie,status='watching')
        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one()
        baseline.observed_at=entry.status_changed_at+timedelta(seconds=1)
        await self.db.commit()
        restores=(await self.db.execute(select(StreamAction).where(
            StreamAction.connection_id==conn.id,StreamAction.action=='restore',
            StreamAction.state=='pending'))).scalars().all()
        self.assertEqual(restores,[])
        with patch('core.stream_actions.dismiss_nuvio',AsyncMock()) as write:
            await dispatch_stream_actions(self.db,self.owner.id)
            write.assert_not_awaited()
        self.assertEqual(baseline.snapshot.get('resume',{}),{})

        # Repeated empty snapshots cannot erase a fresh local Watching edit.
        for _ in range(2):
            await observe_stream_snapshot(self.db,conn,[],[],[],{})
            await self.db.refresh(entry)
            await self.db.refresh(baseline)
            self.assertEqual(entry.status,'watching')
            self.assertEqual((await self.db.execute(select(SyncReview.id).where(
                SyncReview.user_id==self.owner.id,SyncReview.media_id==self.movie.id,
                SyncReview.kind=='playback_removed'))).scalars().all(),[])

        # A later real provider resume is observed, then its removal is a new
        # source change rather than a failed legacy restore.
        await observe_stream_snapshot(self.db,conn,[],[],[record],{key:self.movie.tmdb_id})
        await self.db.refresh(baseline)

        # An empty provider snapshot must not undo the newer local Watching
        # decision while its targeted resume delivery is still unresolved.
        await observe_stream_snapshot(self.db,conn,[],[],[],{})
        await self.db.refresh(entry)
        self.assertEqual(entry.status,'watching')
        reviews=(await self.db.execute(select(SyncReview).where(
            SyncReview.user_id==self.owner.id,SyncReview.media_id==self.movie.id,
            SyncReview.kind=='playback_removed'))).scalars().all()
        self.assertEqual(reviews,[])

    async def test_failed_nuvio_restore_does_not_turn_watching_into_dropped(self):
        from core.stream_actions import dispatch_stream_actions
        from core.tracking_snapshot import observe_stream_snapshot
        from models.tracking import StreamAction

        self.movie.tmdb_id = 987654295
        key = 'tt-pending-restore'
        record = {'content_id': key, 'content_type': 'movie', 'position': 30, 'duration': 100}
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Nuvio fixture',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add(conn)
        await self.db.flush()
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot={'library': [], 'progress': {key: record}, 'resume': {},
                'mappings': {key: self.movie.tmdb_id}, 'watched': [], 'outbound': {}})
        self.db.add(baseline)
        await self.db.commit()
        await self.save(self.movie, status='watching')
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id, TrackedEntry.media_id == self.movie.id,
        ))).scalar_one()
        baseline.observed_at = entry.status_changed_at + timedelta(seconds=1)
        action = StreamAction(user_id=self.owner.id, connection_id=conn.id,
            media_id=self.movie.id, action='restore', payload=record)
        self.db.add(action)
        await self.db.commit()

        with patch('core.stream_actions.push_nuvio_progress', AsyncMock(side_effect=RuntimeError('offline'))):
            await dispatch_stream_actions(self.db, self.owner.id)
        self.assertEqual(action.state, 'cancelled')
        pending_upserts=(await self.db.execute(select(StreamAction).where(
            StreamAction.user_id==self.owner.id,StreamAction.connection_id==conn.id,
            StreamAction.action=='upsert',StreamAction.state=='pending'))).scalars().all()
        self.assertTrue(pending_upserts)
        await observe_stream_snapshot(self.db, conn, [], [], [], {})
        await self.db.refresh(entry)
        self.assertEqual(entry.status, 'watching')
        self.assertEqual((await self.db.execute(select(SyncReview.id).where(
            SyncReview.user_id == self.owner.id, SyncReview.media_id == self.movie.id,
            SyncReview.kind == 'playback_removed',
        ))).scalars().all(), [])

    async def test_deletion_reset_retries_conflict_and_acknowledges_without_library_removal(self):
        from core.stream_actions import dispatch_stream_actions,RemotePlaybackChanged
        from models.tracking import StreamAction
        self.movie.tmdb_id=987654312
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture',push_playback=False,push_watched=True)
        self.db.add(conn);await self.db.commit()
        await self.save(self.movie,status='completed',manual_score=8)
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            snapshot={'mappings':{'tt-delete':self.movie.tmdb_id},'library':['tt-delete']})
        self.db.add(baseline);await self.db.commit()
        result=await self.client.delete(f'/tracking/entry/{self.movie.id}?confirmed=true')
        self.assertEqual(result.status_code,200,result.text)
        marker=(await self.db.execute(select(TrackingDeletion).where(TrackingDeletion.user_id==self.owner.id))).scalar_one()
        action=(await self.db.execute(select(StreamAction).where(StreamAction.user_id==self.owner.id))).scalar_one()
        self.assertEqual(set(action.payload),{'content_id','content_type','deleted_at'})
        with patch('core.stream_actions.dismiss_stremio',AsyncMock(side_effect=RemotePlaybackChanged)):
            await dispatch_stream_actions(self.db,self.owner.id)
        self.assertEqual(action.state,'conflict')
        review=(await self.db.execute(select(SyncReview).where(SyncReview.user_id==self.owner.id,SyncReview.kind=='deletion_conflict'))).scalar_one()
        result=await self.client.post(f'/tracking/recent-events/{review.id}',json={'action':'confirm'})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(action.state,'pending')
        with patch('core.stream_actions.dismiss_stremio',AsyncMock()) as write:
            await dispatch_stream_actions(self.db,self.owner.id)
            await dispatch_stream_actions(self.db,self.owner.id)
            write.assert_awaited_once()
            self.assertTrue(write.await_args.kwargs['reset'])
        self.assertEqual(marker.pending_connections,[])
        self.assertEqual(action.payload,{})
        self.assertEqual(baseline.snapshot['library'],['tt-delete'])

    async def test_tombstone_blocks_provider_readd_until_all_stream_resets_acknowledge(self):
        from core.tracking_snapshot import observe_stream_snapshot

        self.movie.tmdb_id=987654298
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture',push_watched=True)
        self.db.add(conn);await self.db.flush()
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            snapshot={'mappings':{'tt-pending-reset':self.movie.tmdb_id},'library':[],'progress':{},'watched':[]})
        marker=TrackingDeletion(user_id=self.owner.id,media_id=self.movie.id,
            deleted_at=datetime(2026,1,1,12,0),pending_connections=[f'connection:{conn.id}'])
        self.db.add_all([baseline,marker,WatchEvent(user_id=self.owner.id,media_id=self.movie.id,
            completed=True,watched_at=datetime(2026,1,1,13,0))])
        await self.db.commit()

        await observe_stream_snapshot(
            self.db,
            conn,
            [],
            [{'content_id':'tt-pending-reset','content_type':'movie','watched_at':'2026-01-01T13:00:00Z'}],
            [],
            {'tt-pending-reset':self.movie.tmdb_id},
        )

        saved_marker=(await self.db.execute(select(TrackingDeletion).where(
            TrackingDeletion.user_id==self.owner.id,TrackingDeletion.media_id==self.movie.id))).scalar_one()
        self.assertEqual(saved_marker.pending_connections,[f'connection:{conn.id}'])
        self.assertIsNone((await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one_or_none())
        self.assertEqual((await self.db.execute(select(WatchEvent).where(
            WatchEvent.user_id==self.owner.id,WatchEvent.media_id==self.movie.id))).scalars().all(),[])

    async def test_tombstone_readd_accepts_newer_provider_watch_after_all_resets(self):
        from core.tracking_snapshot import observe_stream_snapshot

        self.movie.tmdb_id=987654297
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture',push_watched=True)
        self.db.add(conn);await self.db.flush()
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            snapshot={'mappings':{'tt-fresh-rewatch':self.movie.tmdb_id},'library':[],'progress':{},'watched':[]})
        marker=TrackingDeletion(user_id=self.owner.id,media_id=self.movie.id,
            deleted_at=datetime(2026,1,1,12,0),pending_connections=[])
        review=SyncReview(user_id=self.owner.id,media_id=self.movie.id,kind='outbound_pending',state='pending',message='Pending reset')
        self.db.add_all([
            baseline,
            marker,
            review,
            WatchEvent(user_id=self.owner.id,media_id=self.movie.id,completed=True,
                watched_at=datetime(2026,1,1,13,0)),
        ])
        await self.db.commit()

        await observe_stream_snapshot(
            self.db,
            conn,
            [],
            [{'content_id':'tt-fresh-rewatch','content_type':'movie','watched_at':'2026-01-01T13:00:00Z'}],
            [],
            {'tt-fresh-rewatch':self.movie.tmdb_id},
        )

        entry=(await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==self.movie.id))).scalar_one()
        self.assertEqual(entry.status,'completed')
        self.assertIsNone((await self.db.execute(select(TrackingDeletion).where(
            TrackingDeletion.user_id==self.owner.id,TrackingDeletion.media_id==self.movie.id))).scalar_one_or_none())
        self.assertEqual((await self.db.execute(select(SyncReview).where(
            SyncReview.user_id==self.owner.id,SyncReview.media_id==self.movie.id,
            SyncReview.kind=='outbound_pending'))).scalars().all(),[])

    async def test_tombstone_readd_requires_a_strictly_new_provider_watch_timestamp(self):
        from core.tracking_snapshot import observe_stream_snapshot

        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Fixture',url='https://example.test',token='fixture',push_watched=True)
        self.db.add(conn);await self.db.flush()
        baseline=StreamBaseline(user_id=self.owner.id,connection_id=conn.id,approved=True,
            snapshot={'library':[],'progress':{},'watched':[],'mappings':{}})
        self.db.add(baseline)
        deleted_at=datetime(2026,1,1,12,0)
        cases=(
            ('stale',deleted_at-timedelta(seconds=1)),
            ('equal',deleted_at),
            ('unknown',None),
        )
        for index,(label,watched_at) in enumerate(cases):
            media=Media(title=f'Fixture {label}',media_type=MediaType.movie,tmdb_id=987654290-index)
            key=f'tt-{label}-rewatch'
            self.db.add(media);await self.db.flush()
            baseline.snapshot['mappings'][key]=media.tmdb_id
            self.db.add(TrackingDeletion(user_id=self.owner.id,media_id=media.id,
                deleted_at=deleted_at,pending_connections=[]))
            self.db.add(WatchEvent(user_id=self.owner.id,media_id=media.id,completed=True,watched_at=watched_at))
            await self.db.commit()

            row={'content_id':key,'content_type':'movie'}
            if watched_at is not None:
                row['watched_at']=watched_at.isoformat()+'Z'
            await observe_stream_snapshot(self.db,conn,[],[row],[],{key:media.tmdb_id})

            with self.subTest(timestamp=label):
                self.assertIsNone((await self.db.execute(select(TrackedEntry).where(
                    TrackedEntry.user_id==self.owner.id,TrackedEntry.media_id==media.id))).scalar_one_or_none())
                self.assertIsNotNone((await self.db.execute(select(TrackingDeletion).where(
                    TrackingDeletion.user_id==self.owner.id,TrackingDeletion.media_id==media.id))).scalar_one_or_none())

    async def test_local_deletion_cloud_reset_waits_for_first_import_approval(self):
        from core.cloud_actions import dispatch_cloud_actions

        self.movie.tmdb_id=987654299
        self.db.add(UserSettings(user_id=self.owner.id,mdblist_api_key='fixture-key',mdblist_push_watched=True))
        self.db.add(CloudBaseline(user_id=self.owner.id,provider='mdblist',approved=False,snapshot={}))
        await self.db.commit()
        await self.save(self.movie,status='completed',manual_score=8)

        result=await self.client.delete(f'/tracking/entry/{self.movie.id}?confirmed=true')
        self.assertEqual(result.status_code,200,result.text)
        action=(await self.db.execute(select(CloudAction).where(
            CloudAction.user_id==self.owner.id))).scalar_one()
        marker=(await self.db.execute(select(TrackingDeletion).where(
            TrackingDeletion.user_id==self.owner.id))).scalar_one()
        self.assertEqual(marker.pending_connections,['mdblist'])

        operations=(
            patch('core.cloud_actions.mdblist.remove_watched',AsyncMock()),
            patch('core.cloud_actions.mdblist.remove_ratings',AsyncMock()),
            patch('core.cloud_actions.mdblist.remove_watchlist',AsyncMock()),
        )
        with operations[0] as watched,operations[1] as ratings,operations[2] as watchlist:
            await dispatch_cloud_actions(self.db,self.owner.id)
            watched.assert_not_awaited();ratings.assert_not_awaited();watchlist.assert_not_awaited()
            baseline=(await self.db.execute(select(CloudBaseline).where(
                CloudBaseline.user_id==self.owner.id,CloudBaseline.provider=='mdblist'))).scalar_one()
            baseline.approved=True;await self.db.commit()
            await dispatch_cloud_actions(self.db,self.owner.id)
            watched.assert_awaited_once();ratings.assert_awaited_once();watchlist.assert_awaited_once()
        self.assertEqual(action.state,'applied')
        self.assertEqual(action.payload,{})
        self.assertEqual(marker.pending_connections,[])

    async def test_disabled_stream_reset_is_cancelled_and_marker_tombstone_is_reconciled(self):
        from core.stream_actions import dispatch_stream_actions

        self.movie.tmdb_id=987654281
        conn=MediaServerConnection(user_id=self.owner.id,type='stremio',name='Disabled',
            url='https://example.test',token='fixture',push_watched=False,push_playback=False)
        orphan_conn=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Disabled without key',
            url='https://example.test',token='fixture',push_watched=False,push_playback=False)
        self.db.add_all([conn,orphan_conn]);await self.db.flush()
        action=StreamAction(user_id=self.owner.id,connection_id=conn.id,media_id=self.movie.id,
            action='reset',payload={'content_id':'tt-disabled','content_type':'movie','deleted_at':'2026-01-01T12:00:00+00:00'},
            state='pending',attempts=7,last_error='old retry error')
        conflict=StreamAction(user_id=self.owner.id,connection_id=conn.id,media_id=self.movie.id,
            action='reset',payload={'content_id':'tt-disabled','content_type':'movie','deleted_at':'2026-01-01T12:00:00+00:00'},
            state='conflict',attempts=2,last_error='old conflict')
        marker=TrackingDeletion(user_id=self.owner.id,media_id=self.movie.id,
            pending_connections=[f'connection:{conn.id}',f'connection:{orphan_conn.id}'])
        review=SyncReview(user_id=self.owner.id,media_id=self.movie.id,kind='outbound_pending',
            state='pending',message='Reset pending')
        conflict_review=SyncReview(user_id=self.owner.id,connection_id=conn.id,media_id=self.movie.id,
            kind='deletion_conflict',state='pending',message='Conflict pending')
        self.db.add_all([action,conflict,marker,review,conflict_review]);await self.db.commit()

        with patch('core.stream_actions.dismiss_stremio',AsyncMock()) as write:
            await dispatch_stream_actions(self.db,self.owner.id)
            await dispatch_stream_actions(self.db,self.owner.id)
            write.assert_not_awaited()

        self.assertEqual(action.state,'cancelled')
        self.assertEqual(action.payload,{})
        self.assertEqual(action.last_error,None)
        self.assertEqual(action.attempts,7)
        self.assertEqual(conflict.state,'cancelled')
        self.assertEqual(conflict.payload,{})
        self.assertEqual(marker.pending_connections,[])
        self.assertIsNotNone((await self.db.execute(select(TrackingDeletion).where(
            TrackingDeletion.user_id==self.owner.id,TrackingDeletion.media_id==self.movie.id))).scalar_one_or_none())
        self.assertEqual(review.state,'corrected')
        self.assertEqual(conflict_review.state,'corrected')

    async def test_stream_cleanup_uses_action_specific_push_flags(self):
        from core.stream_actions import cleanup_disabled_stream_actions

        conn=MediaServerConnection(user_id=self.owner.id,type='nuvio',name='Watched only',
            url='https://example.test',token='fixture',push_watched=True,push_playback=False,
            push_collection=True)
        self.db.add(conn);await self.db.flush()
        reset=StreamAction(user_id=self.owner.id,connection_id=conn.id,media_id=self.movie.id,
            action='reset',payload={'content_id':'tt-watch','content_type':'movie','deleted_at':'2026-01-01T12:00:00+00:00'})
        progress=StreamAction(user_id=self.owner.id,connection_id=conn.id,media_id=self.movie.id,
            action='upsert',payload={'content_id':'tt-watch','position':20})
        marker=TrackingDeletion(user_id=self.owner.id,media_id=self.movie.id,
            pending_connections=[f'connection:{conn.id}'])
        self.db.add_all([reset,progress,marker]);await self.db.commit()

        await cleanup_disabled_stream_actions(self.db,self.owner.id)

        self.assertEqual(reset.state,'pending')
        self.assertEqual(progress.state,'cancelled')
        self.assertEqual(progress.payload,{})
        self.assertEqual(marker.pending_connections,[f'connection:{conn.id}'])

    async def test_disabled_cloud_reset_is_cancelled_and_provider_marker_reconciled(self):
        from core.cloud_actions import dispatch_cloud_actions

        settings=UserSettings(user_id=self.owner.id,mdblist_api_key='fixture-key')
        action=CloudAction(user_id=self.owner.id,provider='mdblist',media_id=self.movie.id,
            action='reset',payload={'media_type':'movie','tmdb_id':987654280},attempts=3,last_error='old retry error')
        marker=TrackingDeletion(user_id=self.owner.id,media_id=self.movie.id,
            pending_connections=['mdblist','connection:999'])
        review=SyncReview(user_id=self.owner.id,media_id=self.movie.id,kind='outbound_pending',
            state='pending',message='Reset pending')
        self.db.add_all([settings,action,marker,review]);await self.db.commit()

        with patch('core.cloud_actions._apply_reset',AsyncMock()) as write:
            await dispatch_cloud_actions(self.db,self.owner.id)
            await dispatch_cloud_actions(self.db,self.owner.id)
            write.assert_not_awaited()

        self.assertEqual(action.state,'cancelled')
        self.assertEqual(action.payload,{})
        self.assertEqual(action.last_error,None)
        self.assertEqual(action.attempts,3)
        self.assertEqual(marker.pending_connections,['connection:999'])
        self.assertEqual(review.state,'pending')

    async def test_approved_nuvio_null_dated_episode_watch_propagates_with_watch_only_sync(self):
        from core.tracking_snapshot import observe_stream_snapshot


        self.show.tmdb_id = 987654399
        self.show.tmdb_data = {'tracking_catalogue_refreshed_at': datetime.now().isoformat()}
        canonical_show = Show(title='External fixture show', tmdb_id=self.show.tmdb_id)
        self.db.add(canonical_show)
        await self.db.flush()
        episode = Media(title='S1E1', media_type=MediaType.episode, show_id=canonical_show.id,
                        season_number=1, episode_number=1, release_date='2020-01-01')
        connection = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Nuvio source',
            url='https://example.test', token='fixture', sync_playback=False, sync_watched=True)
        self.db.add_all([episode, connection, TrackedEntry(
            user_id=self.owner.id, media_id=self.show.id, status='watching',
        )])
        await self.db.flush()
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=connection.id, approved=True,
            snapshot={'library': [], 'progress': {'tt-old': {'content_id': 'tt-old', 'position': 20}},
                'resume': {}, 'mappings': {}, 'watched': [],
                'records': {'library': [], 'watched': [], 'progress': []}})
        self.db.add(baseline)
        await self.db.commit()

        key = 'tt-nuvio-episode'
        row = {'content_id': key, 'content_type': 'series', 'season': 1,
               'episode': 1, 'watched_at': None}
        added = await server_sync._apply_nuvio_watch_history(
            self.db, self.owner.id, [row], {key: canonical_show.id},
            {key: self.show.tmdb_id}, include_unknown_dates=True,
        )
        self.assertEqual(added, {episode.id})

        accepted = await observe_stream_snapshot(
            self.db, connection, [], [row], [], {key: self.show.tmdb_id},
            sync_playback=False, sync_watched=True,
        )
        self.assertEqual(accepted, {episode.id})
        await self.db.refresh(baseline)
        self.assertEqual(baseline.snapshot['progress'],
                         {'tt-old': {'content_id': 'tt-old', 'position': 20}})

        # The same provider key is idempotent and an unmaterialized partial
        # pull cannot claim a new delta or remove the canonical watch event.
        repeated = await observe_stream_snapshot(
            self.db, connection, [], [row], [], {key: self.show.tmdb_id},
            sync_playback=False, sync_watched=True,
        )
        incomplete = await observe_stream_snapshot(
            self.db, connection, [], [], [], {}, complete=False,
            sync_playback=False, sync_watched=True,
        )
        self.assertEqual(repeated, set())
        self.assertEqual(incomplete, set())
        event = (await self.db.execute(select(WatchEvent).where(
            WatchEvent.user_id == self.owner.id, WatchEvent.media_id == episode.id,
            WatchEvent.completed.is_(True),
        ))).scalar_one()
        self.assertIsNotNone(event.watched_at)
        self.assertTrue(event.date_inferred)

        # A later provider history entry with a confident date updates this
        # estimate in place instead of adding a duplicate play.
        confident_date = datetime(2024, 5, 6, 12, 30)
        corrected = await server_sync._apply_nuvio_watch_history(
            self.db, self.owner.id, [{**row, 'watched_at': confident_date.isoformat()}],
            {key: canonical_show.id}, {key: self.show.tmdb_id}, include_unknown_dates=True,
        )
        self.assertEqual(corrected, set())
        await self.db.refresh(event)
        self.assertEqual(event.watched_at, confident_date)
        self.assertFalse(event.date_inferred)
        self.assertEqual((await self.db.execute(select(WatchEvent.id).where(
            WatchEvent.user_id == self.owner.id, WatchEvent.media_id == episode.id,
            WatchEvent.completed.is_(True),
        ))).scalars().all(), [event.id])

        # A first import records its baseline for review but never fans out.
        first_connection = MediaServerConnection(user_id=self.owner.id, type='stremio',
            name='First source', url='https://example.test', token='fixture',
            sync_playback=False, sync_watched=True)
        self.db.add(first_connection)
        await self.db.commit()
        first_delta = await observe_stream_snapshot(
            self.db, first_connection, [], [row], [], {key: self.show.tmdb_id},
            sync_playback=False, sync_watched=True,
        )
        self.assertEqual(first_delta, set())
        first_baseline = await self.db.get(StreamBaseline, first_connection.id)
        self.assertFalse(first_baseline.approved)

    async def test_stremio_pending_watches_share_one_provider_write(self):
        from core.watch_intents import queue_watch_intents, dispatch_watch_intents
        from models.watch_intent import WatchIntent
        conn = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Fixture',
            url='https://example.test', token='fixture', push_watched=True)
        self.db.add_all([conn, WatchEvent(user_id=self.owner.id, media_id=self.movie.id,
            completed=True, watched_at=datetime.now())])
        await self.db.flush()
        await queue_watch_intents(self.db, self.owner.id, {self.movie.id, self.show.id})
        await self.db.commit()
        push = AsyncMock(return_value=1)
        with patch('core.tracking_snapshot.require_stream_reconciliation', AsyncMock()), \
             patch('core.settings_store.get_effective_tmdb_key', AsyncMock(return_value='fixture')), \
             patch('core.stremio_delivery.push_connection', push):
            await dispatch_watch_intents(self.db, self.owner.id)
        self.assertEqual(push.await_count, 1)
        self.assertEqual(push.await_args.kwargs['watch_overrides'],
            {self.movie.id: True, self.show.id: False})
        intents = (await self.db.execute(select(WatchIntent).where(
            WatchIntent.user_id == self.owner.id))).scalars().all()
        self.assertEqual([(row.state, row.attempts, row.last_error) for row in intents],
            [('applied', 1, None), ('applied', 1, None)])

    async def test_nuvio_pause_queues_next_up_dismissal_without_active_resume(self):
        from core.stream_actions import queue_local_dismissals
        self.show.tmdb_id = 987650018
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', push_playback=True)
        self.db.add(conn);await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot={'mappings': {'tt-fixture': self.show.tmdb_id}, 'progress': {}}))
        await self.db.commit()
        await queue_local_dismissals(self.db, self.owner.id, self.show)
        await self.db.flush()
        actions = (await self.db.execute(select(StreamAction).where(
            StreamAction.user_id == self.owner.id))).scalars().all()
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, 'dismiss')
        self.assertEqual(actions[0].payload['content_type'], 'series')
        self.assertIn('tt-fixture', actions[0].payload['content_ids'])

    async def test_direct_hidden_status_edits_queue_nuvio_next_up_cleanup(self):
        self.movie.tmdb_id = 987650020
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add(conn); await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot={'mappings': {'tt-fixture-movie': self.movie.tmdb_id}, 'progress': {}}))
        await self.db.commit()

        for status in ('planning', 'paused', 'dropped', 'completed'):
            with self.subTest(status=status):
                response = await self.save(self.movie, status=status)
                self.assertEqual(response.status_code, 200, response.text)
                actions = (await self.db.execute(select(StreamAction).where(
                    StreamAction.connection_id == conn.id,
                    StreamAction.media_id == self.movie.id,
                    StreamAction.action == 'dismiss',
                    StreamAction.state == 'pending',
                ))).scalars().all()
                self.assertEqual(len(actions), 1)
                self.assertIn('tt-fixture-movie', actions[0].payload['content_ids'])

    async def test_nuvio_inferred_removal_dispatches_source_visibility_without_progress_echo(self):
        from core.stream_actions import dispatch_stream_actions, queue_dismissals
        self.show.tmdb_id = 987650021
        self.show.imdb_id = 'tt987650021'
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='paused',
            rating_mode='manual', season_scores={}, progress=0, favorite=False, rewatch_count=0)
        source = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Source',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add_all([entry, source]); await self.db.flush()
        baseline_snapshot = {'mappings': {'tt-source-show': self.show.tmdb_id},
            'progress': {}, 'records': {'watched': [{'content_id': 'tt-source-show', 'content_type': 'series'}]}}
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=source.id, approved=True,
            snapshot=baseline_snapshot)
        self.db.add(baseline); await self.db.commit()
        await queue_dismissals(self.db, source, self.show)
        await self.db.commit()
        action = (await self.db.execute(select(StreamAction).where(
            StreamAction.connection_id == source.id, StreamAction.media_id == self.show.id,
        ))).scalar_one()
        self.assertTrue(action.payload['visibility_only'])

        token_db = AsyncMock(); token_context = AsyncMock()
        token_context.__aenter__.return_value = token_db
        client = object(); client_context = AsyncMock()
        client_context.__aenter__.return_value = client
        visibility = AsyncMock()
        with patch('core.tracking_snapshot.require_stream_reconciliation', AsyncMock()), \
             patch('db.AsyncSessionLocal', return_value=token_context), \
             patch('core.nuvio.httpx.AsyncClient', return_value=client_context), \
             patch('core.nuvio.refresh_session', AsyncMock(return_value=SimpleNamespace(
                 refresh_token='rotated', access_token='fixture'))), \
             patch('core.nuvio.update_next_up_dismissals', visibility), \
             patch('core.nuvio._pull_watched_items', AsyncMock(return_value=baseline_snapshot['records']['watched'])), \
             patch('core.nuvio._pull_watch_progress', AsyncMock(return_value=[])) as pull, \
             patch('core.nuvio._rpc', AsyncMock()) as rpc:
            await dispatch_stream_actions(self.db, self.owner.id)

        self.assertEqual(action.state, 'applied')
        visibility.assert_awaited_once()
        self.assertIn('tt-source-show', visibility.await_args.kwargs['hide'])
        pull.assert_not_awaited()
        rpc.assert_not_awaited()
        self.assertEqual(baseline.snapshot, baseline_snapshot)

    async def test_nuvio_resumption_clears_both_platforms_without_rehiding(self):
        # This visibility fixture mocks episode-history application. Exercise
        # resume-only Watching transitions through the explicit Immediate mode.
        response = await self.client.patch('/tracking/preferences', json={'watch_state_sync': 'immediate'})
        self.assertEqual(response.status_code, 200, response.text)
        from core import nuvio
        from core.nuvio_settings import TVSettings, MobileSettings
        from core.nuvio_visibility import sync_next_up_visibility
        from core.stream_actions import dispatch_stream_actions, queue_local_dismissals
        from core.tracking_snapshot import observe_stream_snapshot

        self.show.tmdb_id = 987650025
        self.show.imdb_id = 'tt987650025'
        key = self.show.imdb_id
        old_alias = 'old-show-alias'
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', server_user_id='3',
            push_playback=True, sync_playback=True, sync_watched=True)
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='paused',
            rating_mode='manual', season_scores={}, progress=1, favorite=False, rewatch_count=0)
        self.db.add_all([conn, entry]); await self.db.flush()
        base = datetime(2026, 9, 20, 12)
        history = [{'content_id': key, 'content_type': 'series', 'season': 1, 'episode': 1,
            'watched_at': int(base.timestamp() * 1000)}]
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot={})
        self.db.add(baseline); await self.db.commit()
        token_context = AsyncMock()
        token_context.__aenter__.return_value = AsyncMock()
        client_context = AsyncMock()
        client_context.__aenter__.return_value = object()
        blobs = {}
        current_progress = []
        operations = []

        async def rpc(_client, _url, _token, operation, params):
            operations.append(operation)
            platform = params['p_platform']
            if operation == 'sync_pull_profile_settings_blob':
                return [{'settings_json': copy.deepcopy(blobs[platform])}]
            self.assertEqual(operation, 'sync_push_profile_settings_blob')
            blobs[platform] = copy.deepcopy(params['p_settings_json'])

        with patch('db.AsyncSessionLocal', return_value=token_context), \
                patch.object(nuvio.httpx, 'AsyncClient', return_value=client_context), \
                patch.object(nuvio, 'refresh_session', AsyncMock(return_value=SimpleNamespace(
                    refresh_token='rotated', access_token='fixture'))), \
                patch.object(nuvio, '_pull_watched_items', AsyncMock(return_value=history)), \
                patch.object(nuvio, '_pull_watch_progress', AsyncMock(side_effect=lambda *args: current_progress)), \
                patch.object(nuvio, '_rpc', AsyncMock(side_effect=rpc)), \
                patch('core.tracking_snapshot.apply_series_observation', AsyncMock(return_value=(False, False))):
            for initial_status in ('paused', 'dropped'):
                for origin in ('anylist', 'tv', 'mobile'):
                    with self.subTest(status=initial_status, origin=origin):
                        await self.db.execute(delete(StreamAction).where(StreamAction.connection_id == conn.id))
                        entry.status = initial_status
                        entry.status_source = 'local'
                        entry.status_changed_at = base + timedelta(minutes=1)
                        baseline.observed_at = base
                        baseline.snapshot = {'mappings': {key: self.show.tmdb_id, old_alias: self.show.tmdb_id},
                            'library': [], 'progress': {}, 'watched': [key + ':1:1'],
                            'records': {'watched': history, 'progress': []}, 'outbound': {}}
                        blobs.clear()
                        blobs.update({'tv': {'version': 1, 'features': {}},
                            'mobile': {'version': 4, 'features': {}}})
                        current_progress = []
                        await self.db.commit()
                        await queue_local_dismissals(self.db, self.owner.id, self.show)
                        await dispatch_stream_actions(self.db, self.owner.id)
                        aliases = {key, old_alias, f'tmdb:{self.show.tmdb_id}'}
                        self.assertEqual(TVSettings.dismissals(blobs['tv']), aliases)
                        self.assertEqual(MobileSettings.dismissals(blobs['mobile']),
                            {alias + '|1|1' for alias in aliases})

                        await observe_stream_snapshot(self.db, conn, [], history, [],
                            {key: self.show.tmdb_id, old_alias: self.show.tmdb_id})
                        self.assertEqual(entry.status, initial_status)
                        self.assertEqual(MobileSettings.dismissals(blobs['mobile']),
                            {alias + '|1|1' for alias in aliases})

                        if origin == 'anylist':
                            response = await self.save(self.show, status='watching')
                            self.assertEqual(response.status_code, 200, response.text)
                        else:
                            # The cloud progress feed is shared; presentation
                            # platform does not change inbound playback evidence.
                            current_progress = [{'content_id': key, 'content_type': 'series',
                                'season': 1, 'episode': 2, 'progress_key': key + '_s1e2',
                                'position': 30000, 'duration': 90000,
                                'updated_at': (base + timedelta(minutes=2)).isoformat() + 'Z'}]
                            await observe_stream_snapshot(self.db, conn, [], history, current_progress,
                                {key: self.show.tmdb_id, old_alias: self.show.tmdb_id})
                        self.assertEqual(entry.status, 'watching')
                        queued = (await self.db.execute(select(StreamAction).where(
                            StreamAction.connection_id == conn.id, StreamAction.state == 'pending',
                            StreamAction.action == 'upsert'))).scalars().all()
                        self.assertEqual(len(queued), 1)
                        self.assertTrue(queued[0].payload['next_up_only'])
                        operations.clear()
                        await dispatch_stream_actions(self.db, self.owner.id)
                        self.assertEqual(queued[0].state, 'applied')
                        self.assertEqual(TVSettings.dismissals(blobs['tv']), set())
                        self.assertEqual(MobileSettings.dismissals(blobs['mobile']), set())
                        self.assertNotIn('sync_push_watch_progress', operations)
                        await sync_next_up_visibility(self.db, conn, history)
                        self.assertEqual(TVSettings.dismissals(blobs['tv']), set())
                        self.assertEqual(MobileSettings.dismissals(blobs['mobile']), set())

    async def test_confirming_inferred_nuvio_removal_requeues_source_visibility(self):
        self.show.tmdb_id = 987650024
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='paused',
            rating_mode='manual', season_scores={}, progress=0, favorite=False, rewatch_count=0)
        source = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Source',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add_all([entry, source]); await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=source.id, approved=True,
            snapshot={'mappings': {'tt-review-source': self.show.tmdb_id}, 'progress': {}}))
        review = SyncReview(user_id=self.owner.id, connection_id=source.id, media_id=self.show.id,
            kind='playback_removed', state='pending', previous_status='watching',
            proposed_status='paused', message='Nuvio: playback disappeared.')
        self.db.add(review); await self.db.commit()

        dispatch = AsyncMock()
        with patch('core.local_outbound.dispatch_queued_tracking_actions', dispatch):
            response = await self.client.post(f'/tracking/recent-events/{review.id}', json={'action': 'confirm'})

        self.assertEqual(response.status_code, 200, response.text)
        dispatch.assert_awaited_once_with(self.owner.id)
        action = (await self.db.execute(select(StreamAction).where(
            StreamAction.connection_id == source.id, StreamAction.media_id == self.show.id,
            StreamAction.action == 'dismiss', StreamAction.state == 'pending'))).scalar_one()
        self.assertTrue(action.payload['visibility_only'])

    async def test_changing_playback_removed_to_hidden_uses_regular_source_dismissal(self):
        self.show.tmdb_id = 987650027
        self.show.imdb_id = 'tt987650027'
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='watching',
            rating_mode='manual', season_scores={}, progress=0, favorite=False, rewatch_count=0)
        source = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Source',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add_all([entry, source]); await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=source.id, approved=True,
            snapshot={'mappings': {'tt-explicit-source': self.show.tmdb_id}, 'progress': {}}))
        review = SyncReview(user_id=self.owner.id, connection_id=source.id, media_id=self.show.id,
            kind='playback_removed', state='pending', previous_status='watching',
            proposed_status='paused', message='Nuvio: playback disappeared.')
        self.db.add(review); await self.db.commit()

        response = await self.client.post(
            f'/tracking/recent-events/{review.id}', json={'action': 'change', 'status': 'dropped'},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.queued_tracking_dispatch.assert_awaited_once_with(self.owner.id)
        await self.db.refresh(entry)
        self.assertEqual(entry.status, 'dropped')
        action = (await self.db.execute(select(StreamAction).where(
            StreamAction.connection_id == source.id, StreamAction.media_id == self.show.id,
            StreamAction.action == 'dismiss', StreamAction.state == 'pending'))).scalar_one()
        self.assertIn('tt-explicit-source', action.payload['content_ids'])
        self.assertNotIn('visibility_only', action.payload)

    async def test_keeping_hidden_status_from_conflict_queues_regular_source_cleanup(self):
        self.show.tmdb_id = 987650026
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='paused',
            rating_mode='manual', season_scores={}, progress=0, favorite=False, rewatch_count=0)
        source = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Source',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add_all([entry, source]); await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=source.id, approved=True,
            snapshot={'mappings': {'tt-conflict-source': self.show.tmdb_id}, 'progress': {}}))
        review = SyncReview(user_id=self.owner.id, connection_id=source.id, media_id=self.show.id,
            kind='conflict', state='pending', previous_status='paused', proposed_status='watching',
            message='Nuvio: imported playback disagrees with local status.')
        self.db.add(review); await self.db.commit()

        dispatch = AsyncMock()
        with patch('core.local_outbound.dispatch_queued_tracking_actions', dispatch):
            response = await self.client.post(f'/tracking/recent-events/{review.id}', json={'action': 'keep'})

        self.assertEqual(response.status_code, 200, response.text)
        dispatch.assert_awaited_once_with(self.owner.id)
        action = (await self.db.execute(select(StreamAction).where(
            StreamAction.connection_id == source.id, StreamAction.media_id == self.show.id,
            StreamAction.action == 'dismiss', StreamAction.state == 'pending'))).scalar_one()
        self.assertNotIn('visibility_only', action.payload)

    async def test_cloud_imported_completion_queues_nuvio_cleanup(self):
        from core.cloud_history_reconciliation import reconcile_cloud_watch_events
        await self.save(self.movie, status='planning')
        self.movie.tmdb_id = 987650025
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add_all([conn, CloudBaseline(user_id=self.owner.id, provider='trakt', approved=True,
            snapshot={})]); await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot={'mappings': {'tt-cloud-movie': self.movie.tmdb_id}, 'progress': {}}))
        watched_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
        self.db.add(WatchEvent(user_id=self.owner.id, media_id=self.movie.id,
            completed=True, watched_at=watched_at))
        await self.db.commit()

        stats = await reconcile_cloud_watch_events(self.db, user_id=self.owner.id,
            provider='trakt', new_media_ids={self.movie.id})

        self.assertEqual(stats['applied'], 1)
        action = (await self.db.execute(select(StreamAction).where(
            StreamAction.connection_id == conn.id, StreamAction.media_id == self.movie.id,
            StreamAction.action == 'dismiss', StreamAction.state == 'pending'))).scalar_one()
        self.assertNotIn('visibility_only', action.payload)
        self.assertIn('tt-cloud-movie', action.payload['content_ids'])

    async def test_nuvio_next_up_only_upsert_dispatches_visibility_without_progress_echo(self):
        from core.stream_actions import dispatch_stream_actions
        self.show.tmdb_id = 987650022
        self.show.imdb_id = 'tt987650022'
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='watching',
            rating_mode='manual', season_scores={}, progress=0, favorite=False, rewatch_count=0)
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add_all([entry, conn]); await self.db.flush()
        baseline_snapshot = {'mappings': {'tt-next-up': self.show.tmdb_id},
            'progress': {}, 'records': {'watched': [{'content_id': 'tt-next-up', 'content_type': 'series'}]}}
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot=baseline_snapshot)
        action = StreamAction(user_id=self.owner.id, connection_id=conn.id, media_id=self.show.id,
            action='upsert', payload={'content_id': 'tt-next-up', 'content_type': 'series',
                'next_up_only': True})
        self.db.add_all([baseline, action]); await self.db.commit()

        token_db = AsyncMock(); token_context = AsyncMock()
        token_context.__aenter__.return_value = token_db
        client = object(); client_context = AsyncMock()
        client_context.__aenter__.return_value = client
        visibility = AsyncMock()
        with patch('core.tracking_snapshot.require_stream_reconciliation', AsyncMock()), \
             patch('db.AsyncSessionLocal', return_value=token_context), \
             patch('core.nuvio.httpx.AsyncClient', return_value=client_context), \
             patch('core.nuvio.refresh_session', AsyncMock(return_value=SimpleNamespace(
                 refresh_token='rotated', access_token='fixture'))), \
             patch('core.nuvio.update_next_up_dismissals', visibility), \
             patch('core.nuvio._pull_watch_progress', AsyncMock(return_value=[])) as pull, \
             patch('core.nuvio._rpc', AsyncMock()) as rpc:
            await dispatch_stream_actions(self.db, self.owner.id)

        self.assertEqual(action.state, 'applied')
        visibility.assert_awaited_once()
        self.assertIn('tt-next-up', visibility.await_args.kwargs['show'])
        pull.assert_awaited_once()
        rpc.assert_not_awaited()
        self.assertEqual(baseline.snapshot, baseline_snapshot)

    async def test_returning_to_watching_cancels_stale_hide_without_a_resume(self):
        from core.stream_actions import queue_restorations
        self.show.tmdb_id = 987650023
        self.show.imdb_id = 'tt987650023'
        entry = TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='watching',
            rating_mode='manual', season_scores={}, progress=0, favorite=False, rewatch_count=0)
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', server_user_id='1', push_playback=True)
        self.db.add_all([entry, conn]); await self.db.flush()
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
            snapshot={'mappings': {'tt-watching-again': self.show.tmdb_id}, 'progress': {}})
        stale = StreamAction(user_id=self.owner.id, connection_id=conn.id, media_id=self.show.id,
            action='dismiss', payload={'content_id': 'tt-watching-again'}, state='pending')
        self.db.add_all([baseline, stale]); await self.db.commit()

        await queue_restorations(self.db, self.owner.id, self.show)

        self.assertEqual(stale.state, 'cancelled')
        queued = (await self.db.execute(select(StreamAction).where(
            StreamAction.connection_id == conn.id, StreamAction.action == 'upsert',
            StreamAction.state == 'pending'))).scalars().all()
        self.assertEqual(len(queued), 1)
        self.assertTrue(queued[0].payload['next_up_only'])
        self.assertIn('tt-watching-again', queued[0].payload['content_ids'])

    async def test_nuvio_watch_delivery_visibility_retries_failure_and_includes_observed_provider_aliases(self):
        from core.nuvio import NuvioAPIError
        from models.watch_intent import WatchIntent
        from core.watch_intents import queue_watch_intents, dispatch_watch_intents
        self.show.tmdb_id = 987650019
        self.show.imdb_id = 'tt987650019'
        canonical = Show(title='Alias fixture', tmdb_id=self.show.tmdb_id,
            tmdb_data={'external_ids': {'imdb_id': self.show.imdb_id}})
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', server_user_id='1', push_watched=True, push_playback=True)
        self.db.add_all([canonical, conn]);await self.db.flush()
        episode = Media(title='Episode', media_type=MediaType.episode, show_id=canonical.id,
            season_number=1, episode_number=1)
        self.db.add(episode);await self.db.flush()
        self.db.add_all([WatchEvent(user_id=self.owner.id, media_id=episode.id, completed=True),
            StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
                snapshot={'mappings': {'tmdb:987650019': '987650019'}})])
        await self.db.commit()
        await queue_watch_intents(self.db, self.owner.id, {episode.id});await self.db.commit()
        visibility = AsyncMock(side_effect=[NuvioAPIError('mobile settings unavailable'), None])
        async def confirm(_url, _token, _profile, additions, removals, *, on_snapshot, **kwargs):
            await on_snapshot(object(), 'access', additions)
            return additions
        with patch('core.tracking_snapshot.require_stream_reconciliation', AsyncMock()), \
             patch('core.nuvio.sync_watched_delta', AsyncMock(side_effect=confirm)), \
             patch.object(nuvio_projection, 'ensure_imdb_ids', AsyncMock()), \
             patch('core.nuvio_visibility.sync_next_up_visibility', visibility):
            await dispatch_watch_intents(self.db, self.owner.id)
            intent = (await self.db.execute(select(WatchIntent).where(
                WatchIntent.connection_id == conn.id))).scalar_one()
            self.assertEqual((intent.state, intent.attempts, intent.last_error), ('pending', 1, 'NuvioAPIError'))
            await dispatch_watch_intents(self.db, self.owner.id)
        self.assertEqual((intent.state, intent.attempts, intent.last_error), ('applied', 2, None))
        self.assertEqual(visibility.await_count, 2)
        self.assertEqual({row['content_id'] for row in visibility.await_args.args[2]},
            {'tmdb:987650019', 'tt987650019'})

    async def test_nuvio_seed_cleanup_uses_show_identity_and_keeps_newer_playback(self):
        self.show.tmdb_id = 987650020
        self.show.imdb_id = 'tt987650020'
        canonical = Show(title='Cleanup fixture', tmdb_id=self.show.tmdb_id)
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Fixture',
            url='https://example.test', token='fixture', push_playback=True)
        self.db.add_all([canonical, conn]);await self.db.flush()
        self.assertNotEqual(canonical.id, self.show.id)
        episode = Media(title='Episode', media_type=MediaType.episode, show_id=canonical.id,
            season_number=1, episode_number=1, release_date='2020-01-01')
        self.db.add(episode);await self.db.flush()
        row = {'content_id': self.show.imdb_id, 'content_type': 'tv', 'position': 1000,
            'duration': 100000, 'season': 1, 'episode': 2,
            'progress_key': f'{self.show.imdb_id}_s1e2', 'last_watched': 1790000000000}
        prior = {**row, 'action': 'upsert', 'synthetic_resume': True,
            'observed_at': datetime.fromtimestamp(row['last_watched']/1000, timezone.utc).isoformat()}
        self.db.add_all([TrackedEntry(user_id=self.owner.id, media_id=self.show.id, status='watching', progress=1),
            WatchEvent(user_id=self.owner.id, media_id=episode.id, completed=True),
            StreamBaseline(user_id=self.owner.id, connection_id=conn.id, approved=True,
                snapshot={'mappings': {self.show.imdb_id: str(self.show.tmdb_id)},
                    'outbound': {self.show.imdb_id: prior}})])
        await self.db.commit()
        self.assertEqual(await nuvio_projection.progress_keys_to_clear(self.db, self.owner.id, conn.id, [row]),
            [row['progress_key']])
        self.assertEqual(await nuvio_projection.progress_keys_to_clear(self.db, self.owner.id, conn.id,
            [{**row, 'position': 18000, 'last_watched': row['last_watched']+10000}]), [])
        self.assertEqual(await nuvio_projection.progress_keys_to_clear(self.db, self.owner.id, conn.id,
            [{**row, 'last_watched': row['last_watched']+10000}]), [])

    async def test_watch_intent_retries_current_state_after_failed_write_and_rapid_rewatch(self):
        from core.watch_intents import queue_watch_intents, dispatch_watch_intents
        from models.watch_intent import WatchIntent

        self.db.add_all([
            MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Nuvio target',
                                  url='https://example.test', token='fixture', push_watched=True),
            MediaServerConnection(user_id=self.owner.id, type='stremio', name='Stremio target',
                                  url='https://example.test', token='fixture', push_watched=True),
        ])
        await self.db.flush()
        connections = (await self.db.execute(select(MediaServerConnection).where(
            MediaServerConnection.user_id == self.owner.id,
        ).order_by(MediaServerConnection.id))).scalars().all()
        event = WatchEvent(user_id=self.owner.id, media_id=self.movie.id,
                           completed=True, watched_at=None)
        self.db.add(event)
        await self.db.flush()
        # Legacy imported rows can retain an unknown watch date. Their event
        # creation time supplies the numeric timestamp required by Nuvio.
        event.watched_at = None
        await self.db.flush()
        inferred_at = event.created_at
        await queue_watch_intents(self.db, self.owner.id, {self.movie.id},
                                  exclude_connection_id=connections[0].id)
        await self.db.commit()
        intents = (await self.db.execute(select(WatchIntent).where(
            WatchIntent.user_id == self.owner.id,
        ))).scalars().all()
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].connection_id, connections[1].id)

        async def failed_writer(_intent, _watched, _watched_at):
            raise RuntimeError('provider unavailable')

        with patch('core.tracking_snapshot.require_stream_reconciliation', AsyncMock()):
            await dispatch_watch_intents(self.db, self.owner.id, writer=failed_writer)
        await self.db.refresh(intents[0])
        self.assertEqual((intents[0].state, intents[0].attempts, intents[0].last_error),
                         ('pending', 1, 'RuntimeError'))

        await self.db.delete(event)
        await self.db.flush()
        await queue_watch_intents(self.db, self.owner.id, {self.movie.id},
                                  exclude_connection_id=connections[0].id)
        replacement_event = WatchEvent(user_id=self.owner.id, media_id=self.movie.id,
                                       completed=True, watched_at=None)
        self.db.add(replacement_event)
        await self.db.flush()
        replacement_event.watched_at = None
        await self.db.flush()
        inferred_at = replacement_event.created_at
        await queue_watch_intents(self.db, self.owner.id, {self.movie.id},
                                  exclude_connection_id=connections[0].id)
        await self.db.commit()

        delivered = []
        async def writer(intent, watched, watched_at):
            delivered.append((intent.connection_id, intent.media_id, watched, watched_at))

        with patch('core.tracking_snapshot.require_stream_reconciliation', AsyncMock()):
            await dispatch_watch_intents(self.db, self.owner.id, writer=writer)
            await dispatch_watch_intents(self.db, self.owner.id, writer=writer)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][:3], (connections[1].id, self.movie.id, True))
        self.assertEqual(delivered[0][3], inferred_at)
        await self.db.refresh(intents[0])
        self.assertEqual((intents[0].state, intents[0].attempts), ('applied', 1))

    async def test_new_watch_intents_are_not_starved_by_the_first_hundred_retries(self):
        from core.watch_intents import dispatch_watch_intents
        from models.watch_intent import WatchIntent

        connection = MediaServerConnection(
            user_id=self.owner.id,
            type='stremio',
            name='Fairness fixture',
            url='https://example.test',
            token='fixture',
            push_watched=True,
        )
        stale_media = [
            Media(title=f'Retry fixture {index}', media_type=MediaType.movie,
                  tmdb_id=980000000 + index)
            for index in range(100)
        ]
        fresh_media = Media(title='Fresh watch fixture', media_type=MediaType.movie,
                            tmdb_id=980001000)
        self.db.add_all([connection, *stale_media, fresh_media])
        await self.db.flush()
        self.db.add_all([
            WatchIntent(
                user_id=self.owner.id,
                connection_id=connection.id,
                media_id=media.id,
                desired_watched=True,
                state='pending',
                attempts=3,
                last_error='TimeoutError',
            )
            for media in stale_media
        ])
        fresh_intent = WatchIntent(
            user_id=self.owner.id,
            connection_id=connection.id,
            media_id=fresh_media.id,
            desired_watched=True,
            state='pending',
            attempts=0,
        )
        self.db.add(fresh_intent)
        await self.db.commit()

        delivered_media_ids = []

        async def writer(intent, watched, watched_at):
            delivered_media_ids.append(intent.media_id)

        with patch('core.tracking_snapshot.require_stream_reconciliation', AsyncMock()):
            await dispatch_watch_intents(self.db, self.owner.id, writer=writer)

        self.assertEqual(len(delivered_media_ids), 100)
        self.assertEqual(delivered_media_ids[0], fresh_media.id)
        await self.db.refresh(fresh_intent)
        self.assertEqual((fresh_intent.state, fresh_intent.attempts), ('applied', 1))

    async def test_nuvio_unwatch_requires_review_for_tracked_series(self):
        from core.tracking_snapshot import observe_stream_snapshot, changed_watch_rows_from_source

        self.show.tmdb_id = 987654499
        show = Show(title='Unwatch fixture', tmdb_id=self.show.tmdb_id)
        self.db.add(show)
        await self.db.flush()
        episode = Media(title='S1E1', media_type=MediaType.episode, show_id=show.id,
                        season_number=1, episode_number=1, release_date='2020-01-01')
        conn = MediaServerConnection(user_id=self.owner.id, type='nuvio', name='Source',
            url='https://example.test', token='fixture', sync_watched=True,
            sync_playback=False, push_watched=True)
        second = Media(title='Second episode', media_type=MediaType.episode, show_id=show.id,
                       season_number=1, episode_number=2, release_date='2020-01-01')
        self.db.add_all([episode, second, conn, TrackedEntry(
            user_id=self.owner.id, media_id=self.show.id, status='watching', progress=2,
        )])
        await self.db.flush()
        for item in (episode, second):
            self.db.add(WatchEvent(user_id=self.owner.id, media_id=item.id, completed=True))
        await self.db.commit()
        row = {'content_id': 'tt-unwatch', 'content_type': 'series',
               'season': 1, 'episode': 1, 'watched_at': None}
        baseline = StreamBaseline(user_id=self.owner.id, connection_id=conn.id,
            approved=True, observed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            snapshot={'library': [], 'progress': {}, 'mappings': {'tt-unwatch': self.show.tmdb_id},
                      'watched': ['tt-unwatch:1:1', 'tt-unwatch:1:2'],
                      'records': {'library': [], 'progress': [], 'watched': [row, {**row, 'episode': 2}]}})
        self.db.add(baseline)
        await self.db.commit()

        removed = set()
        await observe_stream_snapshot(self.db, conn, [], [], [],
            {'tt-unwatch': self.show.tmdb_id}, sync_playback=False,
            removed_watched_ids=removed)
        self.assertEqual(removed, set())
        watched = select(WatchEvent.media_id).where(WatchEvent.user_id == self.owner.id)
        self.assertEqual(set(await self.db.scalars(watched)), {episode.id, second.id})
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id, TrackedEntry.media_id == self.show.id,
        ))).scalar_one()
        self.assertEqual(entry.progress, 2)
        response = await self.client.get('/tracking/recent-events')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['pending'], 1)
        review = response.json()['results'][0]
        context = review['payload']['episode_context']
        self.assertEqual(context['series_title'], show.title)
        self.assertEqual(context['href'], f'/title/{self.show.id}?tab=seasons')
        removal = review['payload']['watch_removal']
        self.assertEqual(removal['providers'], ['nuvio'])
        self.assertEqual([item['number'] for item in removal['episodes']], [1, 2])

        feed = await self.client.get('/tracking/notifications')
        self.assertEqual(feed.status_code, 200, feed.text)
        self.assertEqual(feed.json()['pending'], 1)
        self.assertEqual(feed.json()['results'][0]['payload'], review['payload'])
        self.assertEqual(feed.headers['cache-control'], 'private, no-store')

        with patch('core.sync_reconciliation.deliver_category_review', new_callable=AsyncMock) as deliver:
            response = await self.client.post(f"/tracking/recent-events/{review['id']}", json={
                'action': 'confirm', 'related_review_ids': removal['related_review_ids'],
            })
        self.assertEqual(response.status_code, 200, response.text)
        deliver.assert_awaited_once()
        self.assertEqual(list(await self.db.scalars(watched)), [])
        self.assertEqual(entry.progress, 0)
        # A peer still reporting its unchanged prior watch is not a new edit
        # and must not resurrect the just-removed canonical event.
        peer = MediaServerConnection(user_id=self.owner.id, type='stremio', name='Peer',
            url='https://example.test', token='fixture', sync_watched=True)
        self.db.add(peer)
        await self.db.flush()
        self.db.add(StreamBaseline(user_id=self.owner.id, connection_id=peer.id,
            approved=True, observed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            snapshot={'records': {'watched': [row]}, 'watched': ['tt-unwatch:1:1']}))
        await self.db.commit()
        self.assertEqual(await changed_watch_rows_from_source(self.db, peer, [row]), [])
        repeated = set()
        await observe_stream_snapshot(self.db, conn, [], [], [],
            {'tt-unwatch': self.show.tmdb_id}, sync_playback=False,
            removed_watched_ids=repeated)
        self.assertEqual(repeated, set())

        # A local rewatch newer than the provider's last observation wins over
        # an undated missing row from that provider.
        self.db.add(WatchEvent(user_id=self.owner.id, media_id=episode.id,
                               completed=True, watched_at=None))
        baseline.snapshot = {**baseline.snapshot,
            'watched': ['tt-unwatch:1:1'],
            'records': {**baseline.snapshot['records'], 'watched': [row]}}
        baseline.observed_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
        await self.db.commit()
        newest_event = (await self.db.execute(select(WatchEvent).where(
            WatchEvent.user_id == self.owner.id, WatchEvent.media_id == episode.id,
        ))).scalar_one()
        self.assertGreater(newest_event.created_at, baseline.observed_at)
        newer_local = set()
        await observe_stream_snapshot(self.db, conn, [], [], [],
            {'tt-unwatch': self.show.tmdb_id}, sync_playback=False,
            removed_watched_ids=newer_local)
        self.assertEqual(newer_local, set())
        self.assertEqual(len((await self.db.execute(select(WatchEvent.id).where(
            WatchEvent.user_id == self.owner.id, WatchEvent.media_id == episode.id,
        ))).scalars().all()), 1)

        # Pull-only connections can still report a removal. Keeping the history
        # leaves it in AnyList without writing the watch back to the provider.
        conn.push_watched = False
        baseline.snapshot = {**baseline.snapshot,
            'watched': ['tt-unwatch:1:1'],
            'records': {**baseline.snapshot['records'], 'watched': [row]}}
        baseline.observed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await self.db.commit()
        pull_only_removed = set()
        await observe_stream_snapshot(self.db, conn, [], [], [],
            {'tt-unwatch': self.show.tmdb_id}, sync_playback=False,
            removed_watched_ids=pull_only_removed)
        self.assertEqual(pull_only_removed, set())
        self.assertEqual(len((await self.db.execute(select(WatchEvent.id).where(
            WatchEvent.user_id == self.owner.id, WatchEvent.media_id == episode.id,
        ))).scalars().all()), 1)
        review = (await self.db.scalars(select(SyncReview).where(
            SyncReview.user_id == self.owner.id, SyncReview.kind == 'watch_conflict',
            SyncReview.state == 'pending'))).one()
        with patch('core.sync_reconciliation.deliver_category_review', new_callable=AsyncMock) as deliver:
            response = await self.client.post(f'/tracking/recent-events/{review.id}', json={'action': 'keep'})
        self.assertEqual(response.status_code, 200, response.text)
        deliver.assert_not_awaited()
        self.assertEqual(list(await self.db.scalars(watched)), [episode.id])

    async def test_clear_success_projects_only_selected_scope_and_preserves_local_and_queued_truth(self):
        from core import stremio
        from models.watch_intent import WatchIntent

        conn = MediaServerConnection(
            user_id=self.owner.id, type='stremio', name='Scoped clear fixture',
            url='https://example.test', token='fixture', push_collection=True,
        )
        self.db.add(conn)
        await self.db.flush()
        self.db.add(Collection(user_id=self.owner.id, media_id=self.movie.id))
        await self.db.flush()
        collection = (await self.db.execute(select(Collection).where(
            Collection.user_id == self.owner.id, Collection.media_id == self.movie.id,
        ))).scalar_one()
        self.db.add(CollectionFile(
            collection_id=collection.id, connection_id=conn.id,
            source=CollectionSource.stremio, source_id='tt-scoped',
        ))
        intent = StreamingLibraryIntent(user_id=self.owner.id, media_id=self.movie.id, desired=True)
        self.db.add(intent)
        await self.db.flush()
        delivery = StreamingLibraryDelivery(
            intent_id=intent.id, connection_id=conn.id, desired=True, state='pending', attempts=2,
        )
        watch_intent = WatchIntent(
            user_id=self.owner.id, connection_id=conn.id, media_id=self.movie.id,
            desired_watched=True, state='pending',
        )
        playback_action = StreamAction(
            user_id=self.owner.id, connection_id=conn.id, media_id=self.movie.id,
            action='upsert', payload={'content_id': 'tt-scoped'}, state='pending',
        )
        self.db.add_all([delivery, watch_intent, playback_action])
        previous = {
            'library': ['tt-scoped'], 'watched': ['tt-watched'],
            'progress': {'tt-playback': {'content_id': 'tt-playback'}},
            'resume': {'tt-playback': {'content_id': 'tt-playback'}},
            'outbound': {'tt-playback': {'position': 10}},
            'progress_completed': ['tt-done'],
            'records': {
                'library': [{'content_id': 'tt-scoped'}],
                'watched': [{'content_id': 'tt-watched'}],
                'progress': [{'content_id': 'tt-playback'}],
            },
        }
        baseline = StreamBaseline(
            connection_id=conn.id, user_id=self.owner.id, snapshot=previous, approved=True,
        )
        self.db.add(baseline)
        job = await self._create_clear_job(conn, {'collection': True, 'watched': False, 'playback': False})

        with patch.object(stremio, 'clear_datastore_data', AsyncMock(return_value={
            'collection': 1, 'watched': 0, 'playback': 0,
        })) as clear_remote:
            await self._run_clear_job_in_fixture_session(conn.id, job.id)

        clear_remote.assert_awaited_once_with(
            'fixture', collection=True, watched=False, playback=False,
        )
        await self.db.refresh(baseline)
        await self.db.refresh(job)
        await self.db.refresh(delivery)
        await self.db.refresh(watch_intent)
        await self.db.refresh(playback_action)
        self.assertEqual(job.status, SyncStatus.completed)
        self.assertTrue(baseline.approved)
        self.assertEqual(baseline.snapshot['library'], [])
        self.assertEqual(baseline.snapshot['watched'], previous['watched'])
        self.assertEqual(baseline.snapshot['progress'], previous['progress'])
        self.assertEqual(baseline.snapshot['records']['watched'], previous['records']['watched'])
        self.assertEqual(baseline.snapshot['records']['progress'], previous['records']['progress'])
        self.assertEqual(delivery.state, 'cleared')
        self.assertEqual(watch_intent.state, 'pending')
        self.assertEqual(playback_action.state, 'pending')
        manual_anchor = (await self.db.execute(select(CollectionFile.id).where(
            CollectionFile.collection_id == collection.id,
            CollectionFile.source == CollectionSource.manual,
        ))).scalars().all()
        self.assertEqual(len(manual_anchor), 1)

    async def test_partial_clear_failure_retains_guard_and_blocks_pull_and_outbound(self):
        from core import stremio
        from core.streaming_clear import assert_pull_snapshot_current
        from fastapi import HTTPException
        from core.tracking_snapshot import require_stream_reconciliation

        conn = MediaServerConnection(
            user_id=self.owner.id, type='stremio', name='Failed clear fixture',
            url='https://example.test', token='fixture', push_collection=True,
        )
        self.db.add(conn)
        await self.db.flush()
        connection_id = conn.id
        owner_id = self.owner.id
        self.db.add(StreamBaseline(
            connection_id=conn.id, user_id=self.owner.id,
            snapshot={'library': ['tt-existing'], 'records': {'library': [{'content_id': 'tt-existing'}]}},
            approved=True,
        ))
        job = await self._create_clear_job(conn, {'collection': True, 'watched': False, 'playback': False})

        with patch.object(stremio, 'clear_datastore_data', AsyncMock(side_effect=RuntimeError('readback failed'))):
            await self._run_clear_job_in_fixture_session(conn.id, job.id)

        baseline = await self.db.get(StreamBaseline, connection_id)
        await self.db.refresh(job)
        await self.db.refresh(conn)
        self.assertEqual(job.status, SyncStatus.failed)
        self.assertFalse(baseline.approved)
        self.assertEqual(baseline.snapshot['library'], ['tt-existing'])
        self.assertEqual(baseline.snapshot['clear_guard']['scope'], {
            'collection': True, 'watched': False, 'playback': False,
        })
        with self.assertRaisesRegex(RuntimeError, 'clear is incomplete'):
            await assert_pull_snapshot_current(
                self.db, owner_id, conn, datetime.now(timezone.utc).replace(tzinfo=None),
            )
        with self.assertRaises(HTTPException) as error:
            await require_stream_reconciliation(self.db, conn)
        self.assertEqual(error.exception.status_code, 409)

    async def test_playback_only_clear_suppresses_old_nuvio_next_up_write(self):
        from core import nuvio
        from models.watch_intent import WatchIntent
        from core.watch_intents import dispatch_watch_intents

        self.movie.tmdb_id = 912347
        self.movie.imdb_id = 'tt0912347'
        conn = MediaServerConnection(
            user_id=self.owner.id, type='nuvio', name='Playback clear fixture',
            url='https://example.test', token='fixture', server_user_id='1',
            push_watched=True, push_playback=True,
        )
        self.db.add(conn)
        await self.db.flush()
        baseline = StreamBaseline(
            connection_id=conn.id, user_id=self.owner.id, approved=True,
            snapshot={'mappings': {'tt0912347': self.movie.tmdb_id}, 'progress': {'tt0912347': {'content_id': 'tt0912347'}},
                      'records': {'progress': [{'content_id': 'tt0912347'}]}},
        )
        watch_intent = WatchIntent(
            user_id=self.owner.id, connection_id=conn.id, media_id=self.movie.id,
            desired_watched=True, state='pending',
        )
        self.db.add_all([baseline, watch_intent, WatchEvent(
            user_id=self.owner.id, media_id=self.movie.id, completed=True,
            watched_at=datetime(2026, 1, 1),
        )])
        job = await self._create_clear_job(conn, {'collection': False, 'watched': False, 'playback': True})

        with patch.object(nuvio, 'clear_sync_data', AsyncMock(return_value={
            'collection': 0, 'watched': 0, 'playback': 1,
        })) as clear_remote:
            await self._run_clear_job_in_fixture_session(conn.id, job.id)

        clear_remote.assert_awaited_once()
        await self.db.refresh(watch_intent)
        await self.db.refresh(baseline)
        self.assertEqual(watch_intent.state, 'pending')
        self.assertEqual(baseline.snapshot['playback_clear_watch_visibility_suppressed'], [self.movie.id])

        async def confirm(_url, _token, _profile, additions, removals, *, on_snapshot, **kwargs):
            await on_snapshot(object(), 'access', additions)
            return additions

        with (
            patch.object(nuvio_projection, "ensure_imdb_ids", AsyncMock()),
            patch.object(nuvio, 'sync_watched_delta', AsyncMock(side_effect=confirm)) as watched_write,
            patch('core.nuvio_visibility.sync_next_up_visibility', AsyncMock()) as next_up_write,
        ):
            await dispatch_watch_intents(self.db, self.owner.id)

        watched_write.assert_awaited_once()
        next_up_write.assert_not_awaited()
        await self.db.refresh(watch_intent)
        self.assertEqual(watch_intent.state, 'applied')

    async def test_stremio_full_resync_rebuilds_empty_baseline_without_removal_and_keeps_local_truth(self):
        from models.tracking import StreamBaseline

        started_at = datetime.now(timezone.utc).replace(tzinfo=None)
        conn = MediaServerConnection(
            user_id=self.owner.id, type='stremio', name='Full-resync fixture',
            url='https://example.test', token='fixture',
            sync_collection=True, sync_watched=True, sync_playback=True,
            push_collection=True, push_watched=True, push_playback=True,
        )
        self.movie.tmdb_id = 912345
        self.db.add(conn)
        await self.db.flush()
        self.db.add(Collection(user_id=self.owner.id, media_id=self.movie.id))
        await self.db.flush()
        collection = (await self.db.execute(select(Collection).where(
            Collection.user_id == self.owner.id, Collection.media_id == self.movie.id,
        ))).scalar_one()
        self.db.add(CollectionFile(
            collection_id=collection.id, connection_id=conn.id,
            source=CollectionSource.stremio, source_id=f'{conn.id}:tt-old',
        ))
        local_entry = TrackedEntry(user_id=self.owner.id, media_id=self.movie.id, status='watching')
        self.db.add(local_entry)
        self.db.add(UserSettings(user_id=self.owner.id, tmdb_api_key='fixture-key'))
        old_observation = started_at - timedelta(days=1)
        self.db.add(StreamBaseline(
            connection_id=conn.id, user_id=self.owner.id, approved=True,
            observed_at=old_observation,
            snapshot={
                'library': ['tt-old'], 'progress': {'tt-old': {'content_id': 'tt-old'}},
                'watched': [], 'mappings': {'tt-old': self.movie.tmdb_id},
                'records': {'library': [{'content_id': 'tt-old'}], 'watched': [], 'progress': []},
                'clear_guard': {
                    'job_id': -1, 'scope': {'collection': True, 'watched': False, 'playback': False},
                    'identity': {'token_sha256': 'failed-clear'},
                    'started_at': (started_at - timedelta(hours=1)).isoformat(),
                },
                'playback_clear_watch_visibility_suppressed': [self.movie.id],
            },
        ))
        job = SyncJob(
            user_id=self.owner.id, source=CollectionSource.stremio,
            status=SyncStatus.pending, connection_id=conn.id, job_type='pull',
        )
        self.db.add(job)
        await self.db.commit()

        class _SessionContext:
            async def __aenter__(_self): return self.db
            async def __aexit__(_self, *_args): return False

        async def no_cache():
            return None

        with (
            patch.object(server_sync, 'async_sessionmaker', return_value=lambda: _SessionContext()),
            patch.object(settings_store, 'get_effective_tmdb_key', AsyncMock(return_value='fixture-key')),
            patch.object(server_sync, '_pull_stremio_items', AsyncMock(return_value=([], True, started_at))),
            patch.object(server_sync, '_stremio_records', AsyncMock(return_value=([], [], [], set()))),
            patch.object(server_sync, '_resolve_nuvio_tmdb_ids', AsyncMock(return_value={})),
            patch.object(server_sync, '_stamp_matched_show_warnings', AsyncMock(side_effect=lambda _db, _uid, warnings: warnings)),
            patch.object(server_sync, 'pre_cache_all_collected_bg', new=no_cache),
        ):
            await server_sync._run_stremio_sync(
                self.owner.id, job.id, 0, 0, conn.id, full_resync=True,
            )

        baseline = await self.db.get(StreamBaseline, conn.id)
        await self.db.refresh(job)
        self.assertEqual(job.status, SyncStatus.completed)
        self.assertFalse(baseline.approved)
        self.assertEqual(baseline.snapshot['library'], [])
        self.assertNotIn('clear_guard', baseline.snapshot)
        self.assertNotIn('playback_clear_watch_visibility_suppressed', baseline.snapshot)
        self.assertIsNotNone(await self.db.get(TrackedEntry, local_entry.id))
        file_ids = (await self.db.execute(select(CollectionFile.id).where(
            CollectionFile.collection_id == collection.id,
            CollectionFile.connection_id == conn.id,
        ))).scalars().all()
        self.assertEqual(len(file_ids), 1)

    async def test_fresh_nuvio_import_preserves_existing_local_playback_position(self):
        from models.playback_progress import PlaybackProgress
        from models.tracking import StreamBaseline


        self.movie.tmdb_id = 912346
        conn = MediaServerConnection(
            user_id=self.owner.id, type='nuvio', name='Nuvio fresh-import fixture',
            url='https://example.test', token='fixture', server_user_id='1',
            push_playback=True,
        )
        local_progress = PlaybackProgress(
            user_id=self.owner.id, media_id=self.movie.id,
            progress_percent=0.6, progress_seconds=360,
            updated_at=datetime(2026, 1, 1),
        )
        self.db.add_all([conn, local_progress])
        await self.db.flush()
        self.db.add(StreamBaseline(
            connection_id=conn.id, user_id=self.owner.id,
            snapshot={'records': {'progress': [{
                'content_id': 'tt-local', 'position': 10_000, 'duration': 100_000,
            }]}}, approved=True,
        ))
        await self.db.commit()

        await server_sync._apply_nuvio_progress(
            self.db, self.owner.id,
            [{'content_id': 'tt-local', 'content_type': 'movie',
              'position': 20_000, 'duration': 100_000, 'last_watched': 1_800_000_000_000}],
            {}, {'tt-local': self.movie.tmdb_id}, conn, fresh_import=True,
        )

        await self.db.refresh(local_progress)
        self.assertEqual((local_progress.progress_percent, local_progress.progress_seconds), (0.6, 360))

    async def test_pull_guard_refreshes_cached_baseline_and_rejects_stale_full_resync(self):
        from core.streaming_clear import assert_pull_snapshot_current
        from models.tracking import StreamBaseline

        started_at = datetime.now(timezone.utc).replace(tzinfo=None)
        conn = MediaServerConnection(
            user_id=self.owner.id, type='stremio', name='Stale snapshot fixture',
            url='https://example.test', token='fixture',
        )
        baseline = StreamBaseline(
            connection_id=0, user_id=self.owner.id, snapshot={}, approved=True,
            observed_at=started_at - timedelta(hours=1),
        )
        self.db.add(conn)
        await self.db.flush()
        baseline.connection_id = conn.id
        self.db.add(baseline)
        await self.db.commit()
        cached = await self.db.get(StreamBaseline, conn.id)
        self.assertNotIn('clear_guard', cached.snapshot)

        cached.snapshot = {'clear_guard': {
            'job_id': -1, 'scope': {'collection': True, 'watched': False, 'playback': False},
            'identity': {}, 'started_at': (started_at + timedelta(minutes=1)).isoformat(),
        }}
        cached.observed_at = started_at + timedelta(minutes=1)
        await self.db.commit()

        with self.assertRaisesRegex(RuntimeError, 'predates it'):
            await assert_pull_snapshot_current(
                self.db, self.owner.id, conn, started_at, full_resync=True,
            )

    async def test_cancel_routes_preserve_running_clear_but_cancel_pending_work(self):
        from fastapi import HTTPException
        from routers.sync import abort_sync, cancel_sync_job

        running_clear = SyncJob(user_id=self.owner.id, source=CollectionSource.stremio,
                                job_type='clear', status=SyncStatus.running)
        pending_clear = SyncJob(user_id=self.owner.id, source=CollectionSource.stremio,
                                job_type='clear', status=SyncStatus.pending)
        running_pull = SyncJob(user_id=self.owner.id, source=CollectionSource.stremio,
                               job_type='pull', status=SyncStatus.running)
        other_user_pull = SyncJob(user_id=self.friend.id, source=CollectionSource.stremio,
                                  job_type='pull', status=SyncStatus.running)
        self.db.add_all([running_clear, pending_clear, running_pull, other_user_pull])
        await self.db.commit()

        with self.assertRaises(HTTPException) as rejected:
            await cancel_sync_job(running_clear.id, db=self.db, current_user=self.owner)
        self.assertEqual(rejected.exception.status_code, 404)
        await self.db.refresh(running_clear)
        self.assertEqual(running_clear.status, SyncStatus.running)

        await cancel_sync_job(pending_clear.id, db=self.db, current_user=self.owner)
        await self.db.refresh(pending_clear)
        self.assertEqual(pending_clear.status, SyncStatus.cancelled)
        pending_clear.status = SyncStatus.pending
        await self.db.commit()

        await abort_sync(db=self.db, current_user=self.owner)
        for job in (running_clear, pending_clear, running_pull, other_user_pull):
            await self.db.refresh(job)
        self.assertEqual(running_clear.status, SyncStatus.running)
        self.assertEqual(pending_clear.status, SyncStatus.cancelled)
        self.assertEqual(running_pull.status, SyncStatus.cancelled)
        self.assertEqual(other_user_pull.status, SyncStatus.running)

if __name__=='__main__': unittest.main()
