"""Movie-route parity and source changes against disposable PostgreSQL."""

import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select, update

from core import movie_read_model
from core.config import settings
from core.media_images import BACKGROUND_POLICY_VERSION
from core.read_models import read_document
from dependencies import get_current_user
from models import CatalogueCredit, CatalogueEntity, CatalogueLegacyLink, GlobalSettings, Media
from models.catalogue import CatalogueIdentity, MetadataSnapshot
from models.tracking import MediaFavorite, TrackedEntry
import test_statistics_pg as fixture
import unittest


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class MovieReadModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)

        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for name in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation', 'mt109_movie_detail_sources',
                             'mt150_read_model_field_scopes'):
                    importlib.import_module('migrations.versions.' + name).upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        async with self.Session.begin() as db:
            media = await db.get(Media, self.media_id)
            media.overview = 'Local synopsis'
            media.tmdb_id = 75831
            media.poster_path = '/local.jpg'
            self.work_id = await db.scalar(select(CatalogueLegacyLink.entity_id)
                                           .where(CatalogueLegacyLink.media_id == self.media_id))
            self.person_id = await db.scalar(select(CatalogueEntity.id).where(CatalogueEntity.kind == 'person'))
        self.addCleanup(patch.stopall)
        patch.object(settings, 'movie_detail_read_model', True).start()
        self.path = f'/tracking/title/{self.media_id}?episodes=false'

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def hit(self):
        return (await self.client.get(self.path)).raise_for_status().json()

    async def test_background_refresh_releases_pool_during_provider_and_same_title_waits(self):
        provider_entered = asyncio.Event()
        second_waiting = asyncio.Event()
        finish_provider = asyncio.Event()

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    second_waiting.set()
                return await super().acquire()

        async def external_ids(*args, **kwargs):
            provider_entered.set()
            await finish_provider.wait()
            return {'imdb_id': 'tt9876543'}

        async with self.Session.begin() as db:
            media = await db.get(Media, self.media_id)
            media.imdb_id = None
            media.tmdb_data = {}

        path = f'/tracking/title/{self.media_id}/background'
        with (patch('core.media_images._backdrop_fills', {self.media_id: ObservedLock()}),
              patch('core.settings_store.get_user_tmdb_key', return_value='fixture'),
              patch('core.tmdb.get_external_ids', side_effect=external_ids) as provider):
            first = asyncio.create_task(self.client.get(path))
            second = None
            try:
                await asyncio.wait_for(provider_entered.wait(), 5)
                self.assertEqual(self.engine.pool.checkedout(), 0)
                second = asyncio.create_task(self.client.get(path))
                await asyncio.wait_for(second_waiting.wait(), 5)
                self.assertEqual(self.engine.pool.checkedout(), 0)
            finally:
                finish_provider.set()
                tasks = [first, second] if second else [first]
                results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
            provider.assert_awaited_once()
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0].raise_for_status().json(), results[1].raise_for_status().json())
            self.assertEqual(results[0].json()['background_status']['state'], 'ready')

    async def document(self, *, allow_stale=True):
        async with self.Session() as db:
            return await read_document(db, movie_read_model.movie_key(self.media_id), allow_stale=allow_stale)

    async def test_cold_then_warm_route_retains_live_parity_and_private_entry(self):
        with patch.object(settings, 'movie_detail_read_model', False):
            previous = await self.hit()
        self.assertIsNone(await self.document())
        first = await self.hit()
        for field in ('id', 'title', 'overview', 'poster', 'backdrop', 'entry', 'sources'):
            self.assertEqual(first[field], previous[field], field)
        self.assertFalse(first['people'])
        self.assertTrue(previous['people'])
        with patch('core.media_details._work_credits', side_effect=AssertionError('Warm lookup rebuilt credits')):
            warm = await self.hit()
            self.assertEqual(warm, previous)
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
        people_url = f'/tracking/title/{self.media_id}/people'
        with patch('core.media_credits.fill_screen_credits', return_value='cached'):
            with patch.object(settings, 'movie_detail_read_model', False):
                original_people = (await self.client.get(people_url)).raise_for_status().json()
            with patch('core.media_details._work_credits', side_effect=AssertionError('Warm People rebuilt credits')):
                current_people = (await self.client.get(people_url)).raise_for_status().json()
            self.assertEqual(current_people, original_people)
        prepared = await self.document()
        self.assertEqual(prepared.revision, 1)
        self.assertNotIn('entry', prepared.payload)
        self.assertNotIn('friends', prepared.payload)
        self.viewer = None
        self.assertIsNone((await self.hit())['entry'])
        async with self.Session.begin() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=False))
        self.assertEqual((await self.client.get(self.path)).status_code, 401)

    async def test_credit_and_snapshot_writes_invalidate_only_the_movie(self):
        await self.hit()
        async with self.Session.begin() as db:
            db.add(MetadataSnapshot(provider='tmdb', kind='movie', external_id='75831',
                                    entity_id=self.work_id, payload={'tagline': 'Prepared snapshot'}))
            await db.execute(update(CatalogueCredit).where(CatalogueCredit.work_id == self.work_id,
                CatalogueCredit.contributor_id == self.person_id).values(character_label='New role'))
        self.assertIsNone(await self.document(allow_stale=False))
        self.assertEqual((await self.hit())['tagline'], 'Prepared snapshot')
        next_read = await self.hit()
        self.assertEqual(next_read['people'][0]['characters'], ['New role'])
        self.assertEqual((await self.document()).revision, 2)

        async with self.Session.begin() as db:
            await db.execute(update(CatalogueEntity).where(CatalogueEntity.id == self.person_id)
                             .values(image_url='https://example.test/portrait.jpg'))
        self.assertTrue((await self.document()).stale)
        await self.hit()
        self.assertEqual((await self.hit())['people'][0]['image'], 'https://example.test/portrait.jpg')

    async def test_tmdb_score_from_catalogue_is_served_cold_and_prepared(self):
        async with self.Session.begin() as db:
            await db.execute(update(CatalogueEntity).where(CatalogueEntity.id == self.work_id)
                             .values(attributes={'vote_average': 8.027}))
        self.assertEqual((await self.hit())['tmdb_score'], 8.027)
        self.assertEqual((await self.document()).payload['primary']['tmdb_score'], 8.027)
        with patch('core.movie_read_model.screen_primary', side_effect=AssertionError('Warm lookup rebuilt primary')):
            self.assertEqual((await self.hit())['tmdb_score'], 8.027)

    async def test_warm_movie_uses_backdrop_from_the_same_observation_as_readiness(self):
        now = datetime.now(timezone.utc)
        hero = 'https://image.tmdb.org/t/p/original/selected.jpg'
        observations = [
            (None, now, 'ready'),
            (hero, now, 'ready'),
            (hero, now - timedelta(days=400), 'pending'),
        ]
        await self.hit()
        prepared = await self.document()
        self.assertIsNone(prepared.payload['artwork']['backdrop'])
        for image, fetched_at, state in observations:
            with self.subTest(state=state, image=image):
                async with self.Session.begin() as db:
                    media = await db.get(Media, self.media_id)
                    media.tmdb_data = {'_anylist_backdrop': {
                        'version': BACKGROUND_POLICY_VERSION, 'image': image, 'fetched_at': fetched_at.isoformat(),
                    }}
                # The media row and prepared document are read in separate statements.
                with patch.object(movie_read_model, 'read', return_value=prepared):
                    warm = await self.hit()
                self.assertEqual(warm['background_status']['state'], state)
                self.assertEqual(warm['backdrop'], image)

    async def test_warm_movie_reads_updates_to_independent_favorite_and_character_readiness(self):
        await self.hit()
        async with self.Session.begin() as db:
            await db.execute(TrackedEntry.__table__.delete().where(TrackedEntry.user_id == self.user_id,
                TrackedEntry.media_id == self.media_id))
            db.add(MediaFavorite(user_id=self.user_id, media_id=self.media_id))
            await db.execute(update(Media).where(Media.id == self.media_id).values(screen_character_observation={
                'work': self.work_id, 'media': [75831, None, None], 'images': 2,
                'until': (datetime.now(timezone.utc) + timedelta(hours=1)).replace(tzinfo=None).isoformat(),
            }))
        statements = []

        def capture(conn, cursor, statement, params, context, many):
            statements.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
        try:
            warm = await self.hit()
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
        self.assertIsNone(warm['entry'])
        self.assertTrue(warm['favorite'])
        self.assertEqual(warm['character_status']['state'], 'ready')
        self.assertEqual(warm['character_status']['images'], 2)
        self.assertFalse(any('catalogue_metadata_snapshots' in statement for statement in statements))
        self.viewer = None
        self.assertFalse((await self.hit())['favorite'])

    async def test_warm_movie_readiness_requires_complete_credits_and_reuses_checked_empty_scores(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.Session.begin() as db:
            movie = await db.get(Media, self.media_id)
            movie.external_scores_updated_at = now
            movie.imdb_rating = None
            db.add(MetadataSnapshot(provider='tmdb', kind='movie', external_id='75831', entity_id=self.work_id,
                expires_at=now + timedelta(hours=1), payload={},
                coverage={'detail_credits_version': 3, 'detail_credit_groups': ['cast']}))
        with patch('core.external_scores.effective_mdblist_key', side_effect=AssertionError('Scores are fresh')):
            self.assertTrue((await self.hit())['credits_pending'])
            self.assertFalse((await self.hit())['scores_pending'])
        async with self.Session.begin() as db:
            snapshot = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.external_id == '75831'))
            snapshot.coverage = {'detail_credits_version': 3, 'detail_credit_groups': ['cast', 'crew', 'organizations']}
        await self.hit()
        warm = await self.hit()
        self.assertFalse(warm['credits_pending'])
        self.assertTrue(warm['credits_extension_pending'])
        self.assertIsNone(warm['imdb_score'])

    async def test_parallel_builds_coalesce_and_racing_correction_cannot_publish(self):
        started = asyncio.Event()
        resume = asyncio.Event()
        original = movie_read_model.screen_primary

        async def hold(*args, **kwargs):
            result = await original(*args, **kwargs)
            started.set()
            await resume.wait()
            return result

        with patch.object(movie_read_model, 'screen_primary', side_effect=hold):
            first = asyncio.create_task(movie_read_model._run_build(self.engine, self.media_id))
            try:
                await asyncio.wait_for(started.wait(), 3)
                self.assertFalse(await movie_read_model.build(self.engine, self.media_id))
                async with self.Session.begin() as db:
                    await db.execute(update(Media).where(Media.id == self.media_id).values(title='Corrected'))
            finally:
                resume.set()
            await asyncio.wait_for(first, 5)
        self.assertIsNone(await self.document())
        self.assertEqual((await self.hit())['title'], 'Corrected')
        self.assertEqual((await self.document()).payload['primary']['title'], 'Corrected')
        self.assertEqual((await self.client.get('/tracking/title/2147483647')).status_code, 404)
        self.assertFalse(await movie_read_model.build(self.engine, 2147483647))

    async def test_movie_identity_binding_refreshes_a_local_only_document(self):
        async with self.Session.begin() as db:
            link = await db.get(CatalogueLegacyLink, self.media_id)
            await db.delete(link)
        await self.hit()
        self.assertNotIn('catalogue_id', (await self.document()).payload['details'])
        async with self.Session.begin() as db:
            db.add(CatalogueIdentity(entity_id=self.work_id, namespace='tmdb.movie',
                                     external_id='75831', source='tmdb'))
        self.assertTrue((await self.document()).stale)
        await self.hit()
        self.assertEqual((await self.document()).payload['details']['catalogue_id'], self.work_id)
