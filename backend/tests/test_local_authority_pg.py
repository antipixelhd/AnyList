"""Regression tests for 3.1.4a provider-specific local authority (LOCAL_IGDB_AVAILABLE)."""
import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select

import test_games_pg as fixture
from core import catalogue
from core.catalogue_providers import CatalogueProviders, ProviderError, ProviderHTTP
from core.config import settings
from core.game_background import GameBackground, state, summary, observe
from core.game_browse import GameBrowse, filters
from core.game_browse_sources import GameBrowseSources
from core.game_company_discovery import GameCompanyDiscovery
from core.game_company_works import GameCompanyWorks, JOB as COMPANY_JOB, status as company_works_status
from core.game_editions import GameEditions
from core.game_metadata import GameMetadata, request as request_game_metadata
from core.game_time_to_beat import GameTimeToBeat, JOB as TTB_JOB, view as ttb_view
from core.local_authority import forbid_remote, is_local
from models.catalogue import (
    CatalogueEntity,
    CatalogueIdentity,
    CatalogueRelationship,
    MetadataSnapshot,
)
from models.game_runner import GameMapperItem, GameMapperState


class LocalAuthorityUnitTests(unittest.TestCase):
    def test_default_is_remote_capable_for_fresh_installs(self):
        self.assertFalse(settings.local_igdb_available)
        self.assertFalse(is_local('igdb'))
        self.assertFalse(is_local('tmdb'))
        self.assertFalse(is_local('tvdb'))
        self.assertFalse(is_local('steam'))

    def test_provider_specific_switch_blocks_only_igdb(self):
        with patch.object(settings, 'local_igdb_available', True):
            self.assertTrue(is_local('igdb'))
            self.assertTrue(is_local('IGDB'))
            self.assertFalse(is_local('tmdb'))
            self.assertFalse(is_local('tvdb'))
            self.assertFalse(is_local('steam'))
            self.assertFalse(is_local('rawg'))
            with self.assertRaises(ProviderError) as ctx:
                forbid_remote('igdb')
            self.assertEqual(ctx.exception.code, 'local_authority_only')
            # Mixed providers remain unaffected
            forbid_remote('tmdb')
            forbid_remote('steam')
            # Credentials are not required for IGDB when local
            with patch.object(settings, 'igdb_client_id', ''), patch.object(settings, 'igdb_client_secret', ''):
                providers = CatalogueProviders(ProviderHTTP())
                providers.validate('igdb', 'game')


@unittest.skipUnless(fixture.URL, 'Requires disposable Games PostgreSQL')
class LocalAuthorityDatabaseTests(unittest.IsolatedAsyncioTestCase):
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def asyncSetUp(self):
        await fixture.GamesDatabaseTests.asyncSetUp(self)
        async with self.Session() as db:
            # Base game: 100
            base_entity = await db.get(CatalogueEntity, self.base)
            base_entity.name = 'Chrono Odyssey'
            base_entity.image_url = 'https://images.igdb.com/igdb/image/upload/t_cover_big/co100.jpg'
            base_entity.attributes = {
                'game_class': 'game',
                'igdb_id': '100',
                'igdb_slug': 'chrono-odyssey',
                'release_date': '2024-05-10',
                'release_date_precision': 'day',
                'rating_count': 420,
                'hypes': 95,
                'total_rating': 88.5,
                'genres': ['Role-playing (RPG)'],
                'genre_filters': {'role-playing (rpg)': 'igdb.genre:12'},
                'platforms': [{'id': '6', 'name': 'PC (Microsoft Windows)', 'group': 'PC'}],
                'former_names': ['Project Chrono'],
                'is_erotic': False,
            }
            db.add(CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id='100', source='igdb'))
            db.add(CatalogueIdentity(entity_id=self.base, namespace='steam.app', external_id='555001', source='igdb'))

            # Edition game: 200 linked via version relationship
            edition = CatalogueEntity(
                kind='game',
                name='Chrono Odyssey: Definitive Edition',
                image_url='https://images.igdb.com/igdb/image/upload/t_cover_big/co200.jpg',
                attributes={
                    'game_class': 'expanded_game',
                    'igdb_id': '200',
                    'igdb_slug': 'chrono-odyssey-definitive',
                    'release_date': '2025-02-01',
                    'release_date_precision': 'day',
                    'rating_count': 50,
                },
            )
            db.add(edition)
            await db.flush()
            self.edition_id = edition.id
            db.add(CatalogueIdentity(entity_id=edition.id, namespace='igdb.game', external_id='200', source='igdb'))
            db.add(
                CatalogueRelationship(
                    source_id=edition.id,
                    target_id=self.base,
                    relation='version',
                    provider='igdb',
                    attributes={'game_class': 'expanded_game', 'source_active': True},
                )
            )

            # Erotic game: 300 (must stay hidden when hide_erotic_games=True)
            erotic = CatalogueEntity(
                kind='game',
                name='Chrono Adult Spin',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '300',
                    'igdb_slug': 'chrono-adult',
                    'release_date': '2024-06-01',
                    'rating_count': 200,
                    'hypes': 50,
                    'is_erotic': True,
                    'genres': ['Role-playing (RPG)'],
                    'genre_filters': {'role-playing (rpg)': 'igdb.genre:12'},
                    'platforms': [{'id': '6', 'name': 'PC (Microsoft Windows)', 'group': 'PC'}],
                },
            )
            db.add(erotic)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=erotic.id, namespace='igdb.game', external_id='300', source='igdb'))

            # Confirmed removed game: 301 (must be excluded from browse/search)
            removed = CatalogueEntity(
                kind='game',
                name='Chrono Deleted',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '301',
                    'igdb_slug': 'chrono-deleted',
                    'release_date': '2024-07-01',
                    'rating_count': 500,
                    'source_active': False,
                },
            )
            db.add(removed)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=removed.id, namespace='igdb.game', external_id='301', source='igdb'))

            # Studio organization: 77
            studio = CatalogueEntity(
                kind='organization',
                name='Chrono Softworks',
                image_url='https://images.igdb.com/igdb/image/upload/t_logo_med/cl77.png',
                attributes={'countries': ['JP']},
            )
            db.add(studio)
            await db.flush()
            self.studio_id = studio.id
            db.add(CatalogueIdentity(entity_id=studio.id, namespace='igdb.company', external_id='77', source='igdb'))
            await db.commit()

    def _forbidden_http(self):
        http = ProviderHTTP(session_factory=self.Session)
        http.request = AsyncMock(side_effect=AssertionError('Unexpected remote HTTP call'))
        return http

    async def test_local_igdb_zero_remote_calls_and_admissions(self):
        with patch.object(settings, 'local_igdb_available', True), \
             patch.object(settings, 'igdb_client_id', ''), \
             patch.object(settings, 'igdb_client_secret', ''):
            # 1. Hard guard on direct IGDB transport
            providers = CatalogueProviders(ProviderHTTP(session_factory=self.Session))
            with self.assertRaises(ProviderError) as ctx:
                await providers.igdb('games', 'fields id; limit 1;')
            self.assertEqual(ctx.exception.code, 'local_authority_only')
            with self.assertRaises(ProviderError) as ctx:
                await providers.http.request('igdb', 'POST', 'https://api.igdb.com/v4/games')
            self.assertEqual(ctx.exception.code, 'local_authority_only')

            # 2. catalogue.refresh_metadata stays local
            async with self.Session() as db:
                refreshed = await catalogue.refresh_metadata(db, providers, 'igdb', 'game', '100')
                self.assertEqual(refreshed['status'], 'local')
                self.assertEqual(refreshed['entity_id'], self.base)

            # 3. GameMetadata: cold, warm, missing, concurrent -> zero remote calls & zero demand rows
            meta = GameMetadata(self.Session, providers=providers)
            async def _req():
                async with self.Session() as s:
                    work = await s.get(CatalogueEntity, self.base)
                    return await request_game_metadata(s, work)
            async def _warm(native):
                async with self.Session() as s:
                    return await meta.warm(s, native)
            r1, r2, w1, w2 = await asyncio.gather(_req(), _req(), _warm('100'), _warm('999999'))
            self.assertEqual(r1[0], '100')
            self.assertEqual(r1[1]['state'], 'ready')
            self.assertEqual(r2[0], '100')
            self.assertEqual(r2[1]['state'], 'ready')
            self.assertIsNone(w1)
            self.assertIsNone(w2)
            async with self.Session() as db:
                resolved = await meta.resolve(db, '100')
                self.assertEqual(resolved, self.base)
                self.assertIsNone(await meta.resolve(db, '999999'))

            async with self.Session() as db:
                demand_count = await db.scalar(
                    select(func.count()).select_from(MetadataSnapshot).where(
                        MetadataSnapshot.provider == 'igdb',
                        MetadataSnapshot.kind == 'game',
                    )
                )
                self.assertEqual(demand_count, 0)

            # 4. GameEditions: reads local version relationships without IGDB calls
            editions_service = GameEditions(self.Session, providers)
            ed_first, ed_second = await asyncio.gather(
                editions_service.read(self.base),
                editions_service.read(self.base),
            )
            self.assertEqual(ed_first, ed_second)
            self.assertEqual(len(ed_first['editions']), 1)
            self.assertEqual(ed_first['editions'][0]['id'], self.edition_id)

            # 5. GameTimeToBeat: serves stored projection or unavailable without remote demand
            async with self.Session() as db:
                work = await db.get(CatalogueEntity, self.base)
                ttb_result = await ttb_view(db, work, enqueue=True)
                self.assertEqual(ttb_result['status']['state'], 'unavailable')

            # 6. GameCompanyDiscovery & GameCompanyWorks: local PG only
            company_discovery = GameCompanyDiscovery(self.Session, sources=SimpleNamespace(igdb=AsyncMock(side_effect=AssertionError('no igdb'))))
            found_studios = await company_discovery.search('Chrono')
            self.assertEqual(found_studios['ids'], [self.studio_id])
            self.assertFalse(found_studios['pending'])
            self.assertFalse(found_studios['partial'])

            async with self.Session() as db:
                work_status = await company_works_status(db, self.studio_id, enqueue=True)
                self.assertTrue(work_status['complete'])
                self.assertFalse(work_status['pending'])

            # 7. GameBrowse: facets, popular, newest, trending, search, Show all, empty search, privacy, removals
            sources = GameBrowseSources(self.Session)
            sources.api = providers
            browse = GameBrowse(sources)

            facet = await sources.facets()
            self.assertTrue(any(g['id'] == 'igdb.genre:12' for g in facet['genres']))

            # Popular (default hide_erotic_games=True): excludes erotic (300) and removed (301)
            q_pop = await filters(sources, category='popular')
            pop_page = await browse.page(q_pop, limit=12)
            pop_ids = [r['igdb_id'] for r in pop_page['rows']]
            self.assertIn(100, pop_ids)
            self.assertNotIn(300, pop_ids)
            self.assertNotIn(301, pop_ids)

            # Show all (hide_erotic_games=False, empty policy): shows erotic (300), still excludes removed (301)
            q_all = await filters(sources, category='popular', hide_erotic_games=False, policy={})
            all_page = await browse.page(q_all, limit=12)
            all_ids = [r['igdb_id'] for r in all_page['rows']]
            self.assertIn(100, all_ids)
            self.assertIn(300, all_ids)
            self.assertNotIn(301, all_ids)

            # Search by former name & title
            q_search = await filters(sources, category='popular', q='Project Chrono')
            search_page = await browse.page(q_search, limit=12)
            self.assertEqual([r['igdb_id'] for r in search_page['rows']], [100])

            # Empty search & trending attention
            q_trend = await filters(sources, category='trending', q='')
            trend_page = await browse.page(q_trend, limit=12)
            self.assertIn(100, [r['igdb_id'] for r in trend_page['rows']])

            # CatalogueProviders.search('igdb', 'game', ...)
            quick = await providers.search('igdb', 'game', 'Chrono')
            quick_ids = [r['external_id'] for r in quick]
            self.assertEqual(quick_ids[0], '100')
            self.assertNotIn('301', quick_ids)
            self.assertTrue(next(r['is_erotic'] for r in quick if r['external_id'] == '300'))

            # Mixed-provider hydration: local_games & local_steam_games
            hydrated = await sources.games(identifiers=[100], slugs=['chrono-odyssey'])
            self.assertEqual([r['id'] for r in hydrated], [100])
            steam_mapped = await sources.steam_games([555001])
            self.assertEqual(len(steam_mapped), 1)
            self.assertEqual(steam_mapped[0]['uid'], '555001')
            self.assertEqual(steam_mapped[0]['game']['id'], 100)

    async def test_prequeued_jobs_and_background_mapper_do_not_dispatch_igdb(self):
        # Queue jobs BEFORE switching to local mode (simulating cutover with pending queue)
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        past = now_naive - timedelta(minutes=5)
        async with self.Session() as db:
            db.add_all([
                MetadataSnapshot(
                    provider='igdb',
                    kind='game',
                    external_id='100',
                    entity_id=self.base,
                    payload={},
                    coverage={},
                    fetched_at=past,
                    next_attempt_at=past,
                ),
                MetadataSnapshot(
                    provider='igdb',
                    kind=TTB_JOB,
                    external_id='100',
                    entity_id=self.base,
                    payload={},
                    coverage={},
                    fetched_at=past,
                    next_attempt_at=past,
                ),
                MetadataSnapshot(
                    provider='igdb',
                    kind=COMPANY_JOB,
                    external_id='77',
                    entity_id=self.studio_id,
                    payload={},
                    coverage={},
                    fetched_at=past,
                    next_attempt_at=past,
                ),
            ])
            await db.commit()

        with patch.object(settings, 'local_igdb_available', True):
            providers = CatalogueProviders(ProviderHTTP(session_factory=self.Session))
            meta = GameMetadata(self.Session, providers=providers)
            self.assertFalse(await meta.tick())

            ttb = GameTimeToBeat(self.Session, source=SimpleNamespace(igdb=AsyncMock(side_effect=AssertionError('no igdb'))))
            self.assertFalse(await ttb.tick())

            cw = GameCompanyWorks(self.Session, source=SimpleNamespace(igdb=AsyncMock(side_effect=AssertionError('no igdb'))))
            self.assertIsNone(await cw.claim())

            # GameBackground: seed_releases & contributor(studio) make zero IGDB calls
            bg = GameBackground(self.Session)
            bg.sources.api = providers
            async with self.Session() as db:
                db.add(GameMapperState(id=1, enabled=True, payload={}))
                await db.commit()
                runner = await db.get(GameMapperState, 1)
            await bg.seed_releases(runner)
            studio_item = GameMapperItem(key='studio:77', kind='studio', native='77', entity_id=self.studio_id)
            deadline = await bg.contributor(studio_item)
            self.assertGreater(deadline, now_naive)

    async def test_switching_back_to_remote_restores_remote_path(self):
        with patch.object(settings, 'local_igdb_available', True):
            self.assertTrue(is_local('igdb'))
        # Once disabled again, remote provider path is restored
        self.assertFalse(is_local('igdb'))
        fake_provider = SimpleNamespace(igdb=AsyncMock(return_value=[{
            'id': 100,
            'first_release_date': 1500000000,
            'expanded_games': [],
        }]))
        editions_service = GameEditions(self.Session, fake_provider)
        await editions_service.read(self.base)
        self.assertEqual(fake_provider.igdb.await_count, 1)

    async def test_local_igdb_disables_mapper_control_but_keeps_new_game_observation(self):
        with patch.object(settings, 'local_igdb_available', True):
            async with self.Session() as db:
                runner = await state(db)
                runner.enabled = True
                await db.commit()

                runner = await state(db)
                self.assertFalse(runner.enabled)

                await observe(db, [('100', self.base)], category=1, source='list:local', user_id=self.user.id)
                await db.commit()
                status = await summary(db)

            self.assertFalse(status['enabled'])
            self.assertFalse(status['available'])
            self.assertEqual(status['state'], 'disabled')

        async with self.Session() as db:
            item = await db.get(GameMapperItem, 'game:100')
            self.assertIsNotNone(item)


if __name__ == '__main__':
    unittest.main()
