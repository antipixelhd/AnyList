"""Exercise prepared movie membership through the actual profile list routes."""

import importlib
import unittest
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, select, update

from core import profile_list_read_model, read_models, screen_list
from dependencies import get_current_user
from models import GlobalSettings, Media, MediaType, TrackedEntry, UserProfileData, WatchEvent
from models.base import PrivacyLevel
from models.tracking import MediaFavorite
import test_statistics_pg as fixture


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class ProfileListReadModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)

        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for revision in ('mt108_read_model_foundation', 'mt116_movie_list_read_model'):
                    importlib.import_module(f'migrations.versions.{revision}').upgrade()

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
            self.assertIsNone((await self.document()).payload['members'])
            async with self.Session.begin() as db:
                await db.execute(delete(Media).where(Media.id == extra_id))
            self.assertIsNone(await self.document())
            index = await self.read('index')
            self.assertEqual([row[0] for row in index['results']], [self.media_id])
            self.assertIsNotNone((await self.document()).payload['members'])
