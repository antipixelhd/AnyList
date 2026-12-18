"""Use the existing isolated PostgreSQL fixture, never the app database."""
import asyncio
import importlib
import unittest
from unittest.mock import AsyncMock, patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, event, select, text
import test_statistics_pg as fixture
from core import movie_read_model, read_models
from core import share_preview as preview
from core.share_preview import card_data
from core.tracking_access import catalog_access
from models import CatalogueLegacyLink, GlobalSettings, Media, User, UserProfileData
from models.base import PrivacyLevel
from models.catalogue import CatalogueCredit, CatalogueEntity
from routers.sharing import router


@unittest.skipUnless(fixture.URL, 'Requires explicit disposable statistics PostgreSQL')
class ShareDatabaseTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.StatisticsDatabaseTests.asyncSetUp
    asyncTearDown = fixture.StatisticsDatabaseTests.asyncTearDown
    build = fixture.StatisticsDatabaseTests.build

    async def install_screen_projections(self):
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for version in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation',
                                'mt150_read_model_field_scopes',
                                'mt109_movie_detail_sources', 'mt110_series_detail_sources'):
                    importlib.import_module(f'migrations.versions.{version}').upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)

    async def test_profile_snapshot_and_privacy_are_rechecked_after_image_is_cached(self):
        await self.build()
        self.app.include_router(router)
        self.viewer = None  # Messaging crawlers never have a session or API key.
        with patch.object(preview, 'fetch_image', AsyncMock(return_value=None)):
            response = await self.client.get('/sharing/image', params={'path':'/user/statistics-fixture'})
        self.assertEqual(response.status_code, 200, response.text[:100] if response.status_code != 200 else '')
        self.assertEqual(response.headers['content-type'], 'image/jpeg')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        async with self.Session() as db:
            card, _ = await card_data(db, '/user/statistics-fixture')
            self.assertEqual(card['stats'][0], {'value':'1','label':'Movies watched'})
            profile = await db.get(UserProfileData, self.user_id)
            profile.privacy_level = PrivacyLevel.private
            other = User(email='share-reader@example.test', username='share-reader', api_key='share-reader')
            db.add(other)
            await db.commit()
            self.viewer = other
        for endpoint in ['metadata','image']:
            response = await self.client.get(f'/sharing/{endpoint}', params={'path':'/user/statistics-fixture'}, headers={'Authorization':'Bearer ignored'})
            self.assertEqual(response.status_code, 403)

    async def test_media_and_global_gate(self):
        await self.install_screen_projections()
        self.app.include_router(router)
        self.viewer = None
        async with self.Session() as db:
            media = await db.get(Media, self.media_id)
            media.imdb_rating = 8.3
            await db.commit()
            card, _ = await card_data(db, f'/title/{self.media_id}')
            self.assertEqual(card['title'], 'Fixture movie')
            self.assertEqual(card['stats'], [{'value':'8.3','label':'IMDb'}])
        for endpoint in ['metadata', 'image']:
            with patch.object(preview, 'fetch_image', AsyncMock(return_value=None)):
                response = await self.client.get(f'/sharing/{endpoint}', params={'path':f'/title/{self.media_id}'})
            self.assertEqual(response.status_code, 200, response.text[:100] if response.status_code != 200 else '')
        async with self.Session() as db:
            settings = await db.get(GlobalSettings, 1)
            settings.enable_logged_out_navigation = False
            await db.commit()
        for endpoint in ['metadata', 'image']:
            response = await self.client.get(f'/sharing/{endpoint}', params={'path':f'/title/{self.media_id}'})
            self.assertEqual(response.status_code, 401)
        async with self.Session.begin() as db:
            await db.execute(delete(GlobalSettings).where(GlobalSettings.id == 1))
        self.assertEqual((await self.client.get('/sharing/metadata', params={'path': '/title/2147483647'})).status_code, 401)

    async def test_screen_card_reuses_published_detail_then_tracks_source_changes(self):
        await self.install_screen_projections()
        self.app.include_router(router)
        params = {'path': f'/title/{self.media_id}'}
        share_key = read_models.DocumentKey('screen_share_card', str(self.media_id), 'default', 1)
        async with self.Session.begin() as db:
            work = await db.scalar(select(CatalogueLegacyLink.entity_id).where(CatalogueLegacyLink.media_id == self.media_id))
            director = CatalogueEntity(kind='person', name='Fixture Director', attributes={})
            db.add(director)
            await db.flush()
            db.add(CatalogueCredit(work_id=work, contributor_id=director.id, provider='tmdb',
                                   source_key='preview-director', role='director'))
            director_id = director.id
        queries = []

        def capture(conn, cursor, statement, params, context, many):
            queries.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
        try:
            async with self.Session() as db:
                await catalog_access(db, None)
                media = await db.get(Media, self.media_id)
                (expected, _) = await preview._live_screen_card(db, media)
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
        live_count = len(queries)
        self.assertEqual(expected['subtitle'], 'Fixture Director')
        self.assertTrue(await movie_read_model.build(self.engine, self.media_id))
        with patch('core.media_details._work_credits', side_effect=AssertionError('Rebuilt prepared credits')):
            cold = await self.client.get('/sharing/metadata', params=params)
            self.assertEqual(cold.json(), {'title': expected['title'], 'description': preview.description(expected)})
            queries.clear()
            event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
            try:
                warm = await self.client.get('/sharing/metadata', params=params)
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
        self.assertEqual(warm.json(), cold.json())
        self.assertEqual(len(queries), 1)
        print(f'Settled crawler metadata SQL {live_count} -> {len(queries)}')
        async with self.Session.begin() as db:
            document = await read_models.read_document(db, share_key, allow_stale=False)
            self.assertEqual(document.payload, expected)
            (await db.get(CatalogueEntity, director_id)).name = 'Corrected Director'
            movie = await db.get(Media, self.media_id)
            movie.title = 'Corrected movie'
            movie.poster_path = '/changed.jpg'
        changed = await self.client.get('/sharing/metadata', params=params)
        self.assertEqual(changed.json()['title'], 'Corrected movie')
        self.assertIn('Corrected Director', changed.json()['description'])
        async with self.Session.begin() as db:
            document = await read_models.read_document(db, share_key, allow_stale=False)
            self.assertEqual(document.revision, 2)
            self.assertEqual(document.payload['primary'], '/changed.jpg')
            media = await db.get(Media, self.media_id)
            media.tmdb_data = {'genres': ['Animation'], 'original_language': 'ja'}
            (await db.get(GlobalSettings, 1)).show_anime = False
        for endpoint in ('metadata', 'image'):
            self.assertEqual((await self.client.get(f'/sharing/{endpoint}', params=params)).status_code, 404)
        self.assertEqual((await self.client.get('/sharing/metadata', params={'path': '/title/2147483647'})).status_code, 404)

    async def test_correction_racing_first_screen_publication_rejects_the_outdated_card(self):
        await self.install_screen_projections()
        self.app.include_router(router)
        params = {'path': f'/title/{self.media_id}'}
        started = asyncio.Event()
        corrected = asyncio.Event()
        publish = read_models.publish

        async def hold_publication(*args):
            started.set()
            await asyncio.wait_for(corrected.wait(), timeout=5)
            return await publish(*args)

        with patch.object(preview, 'publish', side_effect=hold_publication):
            crawler = asyncio.create_task(self.client.get('/sharing/metadata', params=params))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                async with self.Session.begin() as db:
                    (await db.get(Media, self.media_id)).title = 'New title'
            finally:
                corrected.set()
                first = await crawler
        self.assertEqual(first.status_code, 200)
        share_key = read_models.DocumentKey('screen_share_card', str(self.media_id), 'default', 1)
        async with self.Session() as db:
            self.assertIsNone(await read_models.read_document(db, share_key))
        settled = await self.client.get('/sharing/metadata', params=params)
        self.assertEqual(settled.json()['title'], 'New title')

    async def test_crawler_metadata_and_image_recover_first_build_cost_on_reuse(self):
        await self.install_screen_projections()
        self.app.include_router(router)
        params = {'path': f'/title/{self.media_id}'}
        async with self.Session.begin() as db:
            media = await db.get(Media, self.media_id)
            media.poster_path = '/poster.jpg'
            media.backdrop_path = '/backdrop.jpg'

        async def live_card(db, path):
            await catalog_access(db, None)
            card, _ = await preview._live_screen_card(db, await db.get(Media, self.media_id))
            return card, None

        statements = []

        def capture(conn, cursor, statement, params, context, many):
            statements.append(statement.strip().split()[0].upper())

        async def replay(loader):
            result = []
            with (
                patch('routers.sharing.card_data', side_effect=loader),
                patch.dict(preview._images, clear=True),
                patch.object(preview, 'fetch_image', AsyncMock(return_value=None)) as fetch,
                patch.object(preview, 'render_card', return_value=b'fixture-image') as render,
            ):
                for turn in range(2):
                    fetch.reset_mock()
                    render.reset_mock()
                    event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
                    try:
                        requests = []
                        for endpoint in ('metadata', 'image'):
                            statements.clear()
                            response = await self.client.get(f'/sharing/{endpoint}', params=params)
                            self.assertEqual(response.status_code, 200, response.text)
                            requests.append((len(statements), sum(
                                operation in ('INSERT', 'UPDATE', 'DELETE') for operation in statements)))
                    finally:
                        event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
                    result.append((requests, fetch.await_count, render.call_count))
            return result

        reference = await replay(live_card)
        fallback = await replay(card_data)
        async with self.Session.begin() as db:
            await db.execute(text("DELETE FROM read_model_documents WHERE namespace = 'screen_share_card'"))
        self.assertTrue(await movie_read_model.build(self.engine, self.media_id))
        prepared = await replay(card_data)
        print(f'Crawler journey ((SQL, DML) per request, artwork fetches, JPEG renders): '
              f'reference {reference}; live miss {fallback}; prepared detail {prepared}')
        for result in (reference, fallback, prepared):
            self.assertEqual([row[1:] for row in result], [(2, 1), (0, 0)])
        for result in (fallback, prepared):
            self.assertEqual(result[1][0], [(1, 0), (1, 0)])
            self.assertLess(sum(sql for sql, _ in result[1][0]), sum(sql for sql, _ in reference[1][0]))

    async def test_contributor_counts_exceed_page_size_and_latest_excludes_future(self):
        async with self.Session() as db:
            actor = CatalogueEntity(kind='person',name='Share Actor', image_url='https://example.test/portrait.jpg', attributes={'birthday':'1980-01-01'})
            db.add(actor)
            await db.flush()
            for index in range(30):
                work = CatalogueEntity(kind='series' if index % 2 else 'movie', name=f'Work {index}',
                    attributes={'release_date':f'2020-01-{index+1:02}', 'vote_count':500,'runtime':100,'backdrop_path':f'/backdrop-{index}.jpg'})
                db.add(work)
                await db.flush()
                db.add_all([CatalogueCredit(work_id=work.id, contributor_id=actor.id, provider='tmdb', source_key=f'{index}-a',role='actor'),
                    CatalogueCredit(work_id=work.id, contributor_id=actor.id, provider='tvdb', source_key=f'{index}-b',role='actor')])
            future = CatalogueEntity(kind='movie',name='Future',attributes={'release_date':'2999-01-01','vote_count':500,'runtime':100,'backdrop_path':'/future.jpg'})
            db.add(future)
            await db.flush()
            db.add(CatalogueCredit(work_id=future.id,contributor_id=actor.id,provider='tmdb',source_key='future',role='actor'))
            await db.commit()
            with patch('core.settings_store.get_user_tmdb_key',AsyncMock(return_value=None)):
                card, _ = await card_data(db, f'/actors/catalogue:{actor.id}')
            self.assertEqual(card['stats'][1:], [{'value':'16','label':'Movies'}, {'value':'15','label':'Series'}])
            self.assertTrue(card['background'].endswith('/backdrop-29.jpg'))
            # Actor-only evidence does not establish a crew portfolio. Give
            # the crew preview its own verified role rather than relying on a
            # person's name/actor credits to populate an unrelated page.
            db.add(CatalogueCredit(work_id=work.id,contributor_id=actor.id,provider='tmdb',source_key='share-director',role='director'))
            await db.commit()
        self.app.include_router(router)
        self.viewer = None
        for path in [f'/actors/catalogue:{actor.id}', f'/person/catalogue:{actor.id}', f'/studio/catalogue:{self.studio_id}']:
            for endpoint in ['metadata', 'image']:
                with patch.object(preview, 'fetch_image', AsyncMock(return_value=None)), \
                     patch('core.settings_store.get_user_tmdb_key', AsyncMock(return_value=None)):
                    response = await self.client.get(f'/sharing/{endpoint}', params={'path': path})
                self.assertEqual(response.status_code, 200, f'{path}: {response.text[:100] if response.status_code != 200 else ""}')
