import asyncio
import importlib
import os
import unittest
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, event, text

import test_statistics_pg as fixtures
from core import profile_social, read_models
from dependencies import get_current_user, get_optional_user_or_api_key
from models import Follow, GlobalSettings, User, UserProfileData
from models.base import PrivacyLevel
from routers.profile import router as profile_router


@unittest.skipUnless(
    os.getenv('STATISTICS_TEST_DATABASE_URL') or os.getenv('TRACKING_TEST_DATABASE_URL'),
    'Requires disposable PostgreSQL',
)
class ProfileSocialTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.StatisticsDatabaseTests.asyncSetUp
    asyncTearDown = fixtures.StatisticsDatabaseTests.asyncTearDown

    async def install_projection(self, minimum=None):
        def setup(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for version in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation', 'mt122_profile_social_sources'):
                    importlib.import_module(f'migrations.versions.{version}').upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(setup)
        if minimum is not None:
            threshold = patch.object(profile_social, 'MIN_VISIBLE_MEMBERS', minimum)
            threshold.start()
            self.addCleanup(threshold.stop)

    async def add_peer(self):
        async with self.Session.begin() as db:
            peer = User(email='peer@example.test', username='peer', api_key='peer-key')
            db.add(peer)
            await db.flush()
            db.add(UserProfileData(user_id=peer.id, privacy_level=PrivacyLevel.public))
        return peer

    async def test_numeric_redirect_looks_up_only_current_authorized_username(self):
        self.app.include_router(profile_router, prefix='/profile')
        self.app.dependency_overrides[get_optional_user_or_api_key] = lambda: self.viewer
        peer = await self.add_peer()
        legacy = f'/profile/{peer.id}'
        redirect = legacy + '/redirect-target'
        queries = []

        def capture(conn, cursor, statement, params, context, many):
            queries.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
        try:
            previous = await self.client.get(legacy)
            previous_count = len(queries)
            queries.clear()
            current = await self.client.get(redirect)
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
        self.assertEqual(previous.status_code, 200, previous.text)
        self.assertEqual(current.json(), {'username': previous.json()['username']})
        self.assertEqual(current.headers['cache-control'], 'private, no-store')
        self.assertEqual(len(queries), 1)
        self.assertGreater(previous_count, len(queries))
        print(f'Numeric profile target SQL {previous_count} -> {len(queries)}, '
              f'response bytes {len(previous.content)} -> {len(current.content)}')

        self.viewer = None
        self.assertEqual((await self.client.get(redirect)).status_code, 200)
        async with self.Session.begin() as db:
            (await db.get(GlobalSettings, 1)).enable_logged_out_navigation = False
        hidden = await self.client.get(redirect)
        missing = await self.client.get('/profile/2147483647/redirect-target')
        self.assertEqual((hidden.status_code, missing.status_code), (404, 404))
        self.assertEqual(hidden.json(), missing.json())
        async with self.Session.begin() as db:
            (await db.get(GlobalSettings, 1)).enable_logged_out_navigation = True
            profile = await db.get(UserProfileData, peer.id)
            profile.privacy_level = PrivacyLevel.private
            (await db.get(User, peer.id)).username = 'renamed-peer'
        self.assertEqual((await self.client.get(redirect)).status_code, 403)
        self.viewer = peer
        owner = await self.client.get(redirect)
        self.assertEqual(owner.json(), {'username': 'renamed-peer'})
        self.assertEqual((await self.client.get('/profile/2147483647/redirect-target')).status_code, 404)

    async def source_state(self, *owners):
        async with self.Session() as db:
            sources = [read_models.Source(profile_social.NAMESPACE, owner) for owner in owners]
            return await read_models.observe_sources(db, sources)

    async def projection(self, owner):
        key = read_models.DocumentKey(profile_social.NAMESPACE, str(owner), 'membership', profile_social.VERSION)
        async with self.Session() as db:
            return await read_models.read_document(db, key, allow_stale=False)

    async def test_people_match_existing_visibility_without_reading_tracked_media(self):
        async with self.Session() as db:
            people = [
                User(email=f'person-{i}@example.test', username=f'person-{i}', api_key=f'person-{i}')
                for i in range(4)
            ]
            db.add_all(people)
            await db.flush()
            for i, person in enumerate(people):
                db.add(UserProfileData(user_id=person.id, privacy_level=PrivacyLevel.private if i == 3 else PrivacyLevel.public))
            db.add_all([
                Follow(follower_id=self.user_id, following_id=people[0].id),
                Follow(follower_id=people[1].id, following_id=self.user_id),
                Follow(follower_id=self.user_id, following_id=people[2].id),
                Follow(follower_id=people[2].id, following_id=self.user_id),
                Follow(follower_id=self.user_id, following_id=people[3].id),
            ])
            await db.commit()
        original = (await self.client.get('/tracking/people/statistics-fixture')).json()
        statements = []
        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.lower())
        event.listen(self.engine.sync_engine, 'before_cursor_execute', record)
        try:
            response = await self.client.get('/tracking/people/statistics-fixture/social')
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', record)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        data = response.json()
        self.assertEqual(data['people'], original['people'])
        self.assertEqual(len(data['people']), 3)
        self.assertFalse(any('tracked_entries' in query or 'from media ' in query or 'tracking_activities' in query for query in statements))
        self.assertNotIn('recent_activity', data)
        self.viewer = None
        public = await self.client.get('/tracking/people/statistics-fixture/social')
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.json()['people'], data['people'])
        async with self.Session() as db:
            profile = await db.get(UserProfileData, self.user_id)
            profile.privacy_level = PrivacyLevel.private
            await db.commit()
        self.assertEqual((await self.client.get('/tracking/people/statistics-fixture/social')).status_code, 403)
        self.assertEqual((await self.client.get('/tracking/people/missing/social')).status_code, 404)

    async def test_prepared_membership_keeps_relationship_visibility_and_counts_current(self):
        await self.install_projection(minimum=0)
        peer = await self.add_peer()
        public = '/tracking/people/statistics-fixture'
        async with self.Session.begin() as db:
            db.add(Follow(follower_id=peer.id, following_id=self.user_id))
        initial = await self.client.get(public + '/social')
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()['people'][0]['username'], peer.username)
        prepared = await self.projection(self.user_id)
        self.assertEqual(prepared.payload['follower_count'], 1)

        statements = []
        def record(conn, cursor, statement, params, context, many):
            statements.append(statement)
        self.viewer = peer
        event.listen(self.engine.sync_engine, 'before_cursor_execute', record)
        try:
            visitor = await self.client.get(public + '/social')
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', record)
        self.assertEqual(len(statements), 1)
        self.assertTrue(visitor.json()['following'])
        self.assertFalse(visitor.json()['follows_you'])
        self.assertEqual(initial.json()['people'], visitor.json()['people'])

        async with self.Session.begin() as db:
            profile = await db.get(UserProfileData, peer.id)
            profile.privacy_level = PrivacyLevel.private
            profile.avatar_path = 'private.webp'
        self.assertEqual(await self.projection(self.user_id), prepared)
        self.viewer = None
        self.assertEqual((await self.client.get(public + '/social')).json()['people'], [])
        self.assertEqual((await self.client.get(public)).json()['counts']['followers'], 1)
        self.assertEqual((await self.client.get('/tracking/people/peer/social')).status_code, 403)
        self.assertIsNone(await self.projection(peer.id))
        async with self.Session.begin() as db:
            (await db.get(GlobalSettings, 1)).enable_logged_out_navigation = False
        self.assertEqual((await self.client.get(public + '/social')).status_code, 401)

    async def test_duplicate_writes_rollback_and_cascade_invalidate_both_endpoints(self):
        await self.install_projection(minimum=0)
        peer = await self.add_peer()
        self.app.include_router(profile_router, prefix='/profile')
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
        self.app.dependency_overrides[get_optional_user_or_api_key] = lambda: self.viewer
        owner_url = '/tracking/people/statistics-fixture/social'
        peer_url = '/tracking/people/peer'
        numeric = f'/profile/{peer.id}'
        owners = (self.user_id, peer.id)
        for route in (owner_url, peer_url + '/social'):
            self.assertEqual((await self.client.get(route)).json()['people'], [])
        old = await self.source_state(*owners)
        requests = await asyncio.gather(
            self.client.post(peer_url + '/follow'),
            self.client.post(numeric + '/follow'),
        )
        self.assertEqual([r.status_code for r in requests], [200, 200])
        added = await self.source_state(*owners)
        self.assertEqual([added[key].revision - old[key].revision for key in old], [1, 1])
        self.assertEqual((await self.projection(self.user_id)).payload['following_count'], 1)
        self.assertEqual((await self.projection(peer.id)).payload['follower_count'], 1)

        async with self.Session() as db:
            await db.execute(delete(Follow).where(Follow.following_id == peer.id))
            await db.rollback()
        self.assertEqual(await self.source_state(*owners), added)
        self.assertTrue((await self.client.get(peer_url + '/social')).json()['following'])
        self.assertEqual((await self.client.get(numeric)).json()['follower_count'], 1)

        self.assertEqual((await self.client.delete(peer_url + '/follow')).json(), {'following': False})
        removed = await self.source_state(*owners)
        self.assertEqual([removed[key].revision - added[key].revision for key in old], [1, 1])
        self.assertEqual((await self.client.delete(numeric + '/follow')).json(), {'status': 'unfollowed'})
        self.assertEqual(await self.source_state(*owners), removed)
        self.assertEqual((await self.client.get(owner_url)).json()['people'], [])

        self.assertEqual((await self.client.post(peer_url + '/follow')).status_code, 200)
        async with self.Session.begin() as db:
            await db.execute(delete(User).where(User.id == peer.id))
        self.assertIsNone(await self.projection(self.user_id))
        self.assertIsNone(await self.projection(peer.id))
        self.assertEqual((await self.client.get(owner_url)).json()['people'], [])
        self.assertEqual((await self.client.get(peer_url + '/social')).status_code, 404)

    async def test_large_membership_uses_complete_live_fallback_and_reuses_counts(self):
        await self.install_projection(minimum=0)
        peer = await self.add_peer()
        social = '/tracking/people/statistics-fixture/social'
        async with self.Session.begin() as db:
            db.add_all([Follow(follower_id=self.user_id, following_id=peer.id),
                        Follow(follower_id=peer.id, following_id=self.user_id)])
        with patch.object(profile_social, 'CAP', 1):
            cold = await self.client.get(social)
            self.assertEqual(cold.status_code, 200, cold.text)
            prepared = await self.projection(self.user_id)
            self.assertEqual(prepared.payload, {'following_count': 1, 'follower_count': 1})
            later = await self.client.get(social)
            self.assertEqual(later.json(), cold.json())
            self.assertEqual(await self.projection(self.user_id), prepared)
            self.assertTrue(later.json()['people'][0]['following'])
            self.assertTrue(later.json()['people'][0]['follower'])

    async def test_account_delete_and_follow_lock_survivor_revisions_in_the_same_order(self):
        await self.install_projection()
        peer = await self.add_peer()
        async with self.Session.begin() as db:
            later = User(email='later@example.test', username='later', api_key='later-key')
            db.add(later)
            await db.flush()
            db.add_all([Follow(follower_id=peer.id, following_id=later.id),
                        Follow(follower_id=self.user_id, following_id=peer.id)])
        async with self.Session() as follow_db, self.Session() as deletion_db:
            # Pause the follow writer after it has taken the lower survivor lock.
            await follow_db.execute(text("""SELECT 1 FROM read_model_source_revisions
                WHERE scope = 'profile_social' AND source_id = :id FOR UPDATE"""), {'id': self.user_id})
            deletion_pid = await deletion_db.scalar(text('SELECT pg_backend_pid()'))
            delete_account = asyncio.create_task(deletion_db.execute(delete(User).where(User.id == peer.id)))
            try:
                # The delete must wait at the lower lock while the higher one stays available.
                for _ in range(100):
                    if await follow_db.scalar(text('SELECT cardinality(pg_blocking_pids(:pid))'), {'pid': deletion_pid}):
                        break
                    await asyncio.sleep(.01)
                else:
                    self.fail('Account deletion did not reach the contested revision')
                await follow_db.execute(text("SET LOCAL lock_timeout = '500ms'"))
                follow_db.add(Follow(follower_id=self.user_id, following_id=later.id))
                await follow_db.commit()
                await asyncio.wait_for(delete_account, 2)
                await deletion_db.commit()
            finally:
                if not delete_account.done():
                    delete_account.cancel()
                    await asyncio.gather(delete_account, return_exceptions=True)
        social = (await self.client.get('/tracking/people/statistics-fixture/social')).json()
        self.assertEqual(social['people'], [])  # The remaining followed account has no public profile.
        self.assertEqual((await self.client.get('/tracking/people/statistics-fixture')).json()['counts']['following'], 1)

    async def test_small_social_graph_skips_publication(self):
        await self.install_projection()
        peer = await self.add_peer()
        self.app.include_router(profile_router, prefix='/profile')
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
        self.assertEqual((await self.client.post(f'/profile/{peer.id}/follow')).status_code, 200)
        social = (await self.client.get('/tracking/people/statistics-fixture/social')).json()
        self.assertEqual([person['username'] for person in social['people']], [peer.username])
        self.assertIsNone(await self.projection(self.user_id))
        self.assertIsNone(await self.projection(peer.id))
