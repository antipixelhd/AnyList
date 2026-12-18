"""Verify publication, invalidation and access against migrated PostgreSQL."""

import asyncio
import importlib
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import delete, select, update

from core.read_models import DocumentKey, Source, SourceRevision, available_document, observe_sources, publish
from core.tracking_access import catalog_access
from models import CatalogueCredit, CatalogueEntity, CatalogueLegacyLink, GlobalSettings, Media, MediaType, TrackedEntry, User
import test_statistics_pg as fixture


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class ReadModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)
        await self.migrate('upgrade')
        self.key = DocumentKey('title', str(self.media_id), 'en', 1)
        self.media_source = Source('media', self.media_id)
        self.link_source = Source('media_link', self.media_id)

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def migrate(self, direction):
        def run(conn):
            with Operations.context(MigrationContext.configure(conn)):
                names = ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation',
                         'mt150_read_model_field_scopes')
                for name in (names if direction == 'upgrade' else reversed(names)):
                    migration = importlib.import_module('migrations.versions.' + name)
                    getattr(migration, direction)()

        async with self.engine.begin() as conn:
            await conn.run_sync(run)

    async def prepare(self, key, sources, payload):
        async with self.Session.begin() as db:
            revisions = await observe_sources(db, sources)
            self.assertTrue(await publish(db, key, revisions, payload))
        return revisions

    async def read(self, key, viewer=None, **options):
        async with self.Session() as db:
            return await available_document(db, key, authorize=lambda: catalog_access(db, viewer),
                                            **{'enabled': True, **options})

    async def test_duplicate_and_out_of_order_publication_keep_current_document(self):
        sources = [self.media_source, self.link_source]
        initial = await self.prepare(self.key, sources, {'title': 'Fixture movie'})
        self.assertEqual(initial[self.media_source], SourceRevision(0))
        await self.prepare(self.key, sources, {'title': 'Fixture movie'})
        self.assertEqual((await self.read(self.key)).revision, 1)

        other = DocumentKey('entity', str(self.studio_id), 'en', 1)
        await self.prepare(other, [Source('entity', self.studio_id)], {'name': 'Fixture Studio'})
        async with self.Session() as write, self.Session() as old_builder:
            await write.execute(update(Media).where(Media.id == self.media_id).values(title='Corrected'))
            publication = asyncio.create_task(publish(old_builder, self.key, initial, {'title': 'Old'}))
            try:
                # The writer has published the revision in the same transaction
                # and the old builder must wait for that transaction to finish.
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(publication), .1)
            finally:
                await write.commit()
            self.assertFalse(await asyncio.wait_for(publication, 3))

        marked = await self.read(self.key)
        self.assertTrue(marked.stale)
        self.assertEqual(marked.payload, {'title': 'Fixture movie'})
        self.assertIsNone(await self.read(self.key, allow_stale=False))
        self.assertFalse((await self.read(other)).stale)
        await self.prepare(self.key, sources, {'title': 'Corrected'})
        self.assertEqual((await self.read(self.key)).revision, 2)

        async with self.Session.begin() as db:
            await db.execute(delete(CatalogueLegacyLink).where(CatalogueLegacyLink.media_id == self.media_id))
        self.assertTrue((await self.read(self.key)).stale)

    async def test_rollback_and_source_deletion_never_expose_partial_publication(self):
        async with self.Session.begin() as db:
            media = Media(title='New local movie', media_type=MediaType.movie)
            db.add(media)
            await db.flush()
        source = Source('media', media.id)
        key = DocumentKey('title', str(media.id), 'en', 1)
        initial = await self.prepare(key, [source], {'title': media.title})
        with self.assertRaisesRegex(RuntimeError, 'projection interrupted'):
            async with self.Session.begin() as uncommitted:
                self.assertTrue(await publish(uncommitted, key, initial, {'title': 'Uncommitted'}))
                self.assertEqual((await self.read(key)).payload, {'title': media.title})
                raise RuntimeError('projection interrupted')
        self.assertEqual((await self.read(key)).revision, 1)

        async with self.Session.begin() as db:
            await db.execute(delete(Media).where(Media.id == media.id))
        self.assertIsNone(await self.read(key))
        async with self.Session.begin() as db:
            self.assertFalse(await publish(db, key, initial, {'title': media.title}))
            self.assertTrue((await observe_sources(db, [source]))[source].deleted)

    async def test_access_and_live_fallback_keep_viewer_state_current(self):
        public = {'title': 'Fixture movie'}
        await self.prepare(self.key, [self.media_source], public)
        translated = DocumentKey('title', self.key.identity, 'de', 1)
        await self.prepare(translated, [self.media_source], {'title': 'Andere Sprache'})
        self.assertEqual((await self.read(translated)).payload, {'title': 'Andere Sprache'})
        newer = DocumentKey('title', self.key.identity, 'en', 2)
        self.assertIsNone(await self.read(newer))
        async with self.Session.begin() as db:
            second = User(username='second-viewer', email='second-viewer@example.test', api_key='second-fixture')
            db.add(second)
            await db.flush()
            db.add(TrackedEntry(user_id=second.id, media_id=self.media_id, status='planning', notes='Second note'))
            await db.execute(update(TrackedEntry).where(TrackedEntry.user_id == self.user_id).values(notes='First note'))

        async def route(viewer, enabled):
            async with self.Session() as db:
                document = await available_document(db, self.key, authorize=lambda: catalog_access(db, viewer),
                                                    enabled=enabled)
                title = document.payload if document else {'title': (await db.get(Media, self.media_id)).title}
                note = await db.scalar(select(TrackedEntry.notes).where(
                    TrackedEntry.user_id == (viewer.id if viewer else None), TrackedEntry.media_id == self.media_id))
                return {**title, 'notes': note}

        self.assertEqual(await route(self.viewer, True), {**public, 'notes': 'First note'})
        self.assertEqual(await route(second, True), {**public, 'notes': 'Second note'})
        self.assertEqual(await route(second, False), await route(second, True))
        self.assertEqual((await self.read(self.key)).payload, public)
        async with self.Session.begin() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=False))
        for enabled in (False, True):
            with self.assertRaises(HTTPException) as denied:
                await route(None, enabled)
            self.assertEqual(denied.exception.status_code, 401)
        self.assertEqual(await route(self.viewer, True), {**public, 'notes': 'First note'})

    async def test_entity_content_invalidation_and_migration_round_trip(self):
        entity = Source('entity', self.studio_id)
        await self.prepare(self.key, [entity], {'name': 'Fixture Studio'})
        async with self.Session.begin() as db:
            await db.execute(update(CatalogueEntity).where(CatalogueEntity.id == self.studio_id)
                             .values(name='Fixture Studio'))
        self.assertFalse((await self.read(self.key)).stale)
        async with self.Session.begin() as db:
            await db.execute(update(CatalogueEntity).where(CatalogueEntity.id == self.studio_id)
                             .values(name='Corrected studio'))
        self.assertTrue((await self.read(self.key)).stale)
        await self.migrate('downgrade')
        await self.migrate('upgrade')
        self.assertIsNone(await self.read(self.key))
        await self.prepare(self.key, [entity], {'name': 'Corrected studio'})
        self.assertEqual((await self.read(self.key)).payload['name'], 'Corrected studio')

    async def test_detail_dependencies_use_selective_entity_projections(self):
        key = DocumentKey('movie_detail', str(self.media_id), 'original', 3)
        async with self.Session() as db:
            work_id = await db.scalar(select(CatalogueLegacyLink.entity_id).where(
                CatalogueLegacyLink.media_id == self.media_id))
            person_id = await db.scalar(select(CatalogueCredit.contributor_id).where(
                CatalogueCredit.work_id == work_id, CatalogueCredit.role == 'actor'))
        work = Source('title_display', work_id)
        person = Source('entity_display', person_id)
        await self.prepare(key, [work, person], {'details': {'people': []}})

        async with self.Session.begin() as db:
            await db.execute(update(CatalogueEntity).where(CatalogueEntity.id == person_id)
                             .values(description='Biography changed'))
        self.assertFalse((await self.read(key)).stale)

        async with self.Session.begin() as db:
            await db.execute(update(CatalogueEntity).where(CatalogueEntity.id == person_id)
                             .values(image_url='https://example.test/actor.jpg'))
        self.assertTrue((await self.read(key)).stale)

        await self.prepare(key, [work, person], {'details': {'people': []}})
        async with self.Session.begin() as db:
            await db.execute(update(CatalogueEntity).where(CatalogueEntity.id == work_id)
                             .values(field_sources={'attributes.unused': 'fixture'}))
        self.assertFalse((await self.read(key)).stale)
