"""Local contributor cutover on an isolated PostgreSQL schema."""
import unittest
from unittest.mock import AsyncMock, patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select, text

import test_statistics_pg as fixture
from core import contributor_search as search
from core.contributor_search_backfill import backfill
from core.local_contributor_search import local_results
from dependencies import get_current_user
from migrations.versions import mt141_contributor_discovery as migration
from migrations.versions import mt142_contributor_ranks as ranks
from migrations.versions import mt143_contributor_names as names
from migrations.versions import mt144_quick_title_prefixes as prefixes
from core.contributor_ranks import drain
from models import GlobalSettings, Media, UserProfileData
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class LocalContributorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                ranks.upgrade()
                names.upgrade()
                prefixes.upgrade()
                prefixes.downgrade()
                names.downgrade()
                names.upgrade()
                prefixes.upgrade()
        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        async with self.Session() as db:
            actor = await db.scalar(select(CatalogueEntity.id).where(CatalogueEntity.name == 'Fixture Actor'))
            db.add(CatalogueIdentity(entity_id=actor, namespace='tmdb.person', external_id='900004', source='tmdb'))
            await db.commit()
            for label in ('work', 'credit'):
                last = 0
                while last is not None:
                    last, _ = await backfill(db, label, last, 2)
                self.assertEqual((await backfill(db, label))[1], 0)
        self.assertGreater(await drain(self.Session), 0)
        enabled = patch.object(search.app_settings, 'local_contributor_search_enabled', True)
        enabled.start()
        self.addCleanup(enabled.stop)
        search._candidate_cache._store.clear()

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def test_only_linked_roots_compete_for_name_slots(self):
        from core.local_contributor_search import indexed_names
        async with self.Session() as db:
            title = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind == 'movie'))
            people = [CatalogueEntity(kind='person', name='Shared Name', attributes={}) for _ in range(20)]
            db.add_all(people)
            await db.flush()
            for person in people:
                db.add(CatalogueIdentity(entity_id=person.id, namespace='tvdb.person',
                    external_id=str(person.id), source='tvdb'))
                db.add(CatalogueCredit(work_id=title.id, contributor_id=person.id, provider='tvdb',
                    role='actor', source_key=str(person.id)))
            db.add(CatalogueIdentity(entity_id=people[-2].id, namespace='imdb.person', external_id='nm123', source='imdb'))
            db.add(CatalogueIdentity(entity_id=people[-1].id, namespace='tmdb.person', external_id='123', source='tmdb'))
            await db.flush()
            expected = {p.id for p in people[-2:]}
            for kind in ('people', 'actor', 'all'):
                rows = await indexed_names(db, 'Shared Name', kind, 'movies_series', preview=True)
                self.assertEqual({row.entity_id for row in rows}, expected)
                groups = await search.local_matches(db, 'Shared Name', kind)
                self.assertEqual({row['key'] for row in groups['actor']}, {f'catalogue:{i}' for i in expected})

    async def test_authenticated_hit_needs_no_providers_or_filmography(self):
        self.viewer.games_access = True
        statements = []
        def record(conn, cursor, statement, *args):
            statements.append(statement)
        event.listen(self.engine.sync_engine, 'before_cursor_execute', record)
        try:
            with patch.object(search.settings_store, 'get_user_tmdb_key', AsyncMock(side_effect=AssertionError())), \
                 patch.object(search, 'discover_people', AsyncMock(side_effect=AssertionError())), \
                 patch.object(search, 'discover_companies', AsyncMock(side_effect=AssertionError())):
                for q in ('Fixture Actor', 'Fixture Actro', 'Fi'):
                    response = await self.client.get('/tracking/quick-search/contributors',
                        params={'q':q, 'kind':'people', 'group_people':'true', 'search_id':'abcdefghijklmnop'})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()['results']['people'][0]['name'], 'Fixture Actor')
                    self.assertFalse(response.json()['verification_pending'])
            self.assertTrue(any('FROM contributor_rank r' in s for s in statements))
            self.assertFalse(any(table in s for s in statements for table in
                ('catalogue_credits', 'catalogue_contributor_evidence', 'contributor_search_credit',
                 'contributor_search_work', 'search_demand')))
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', record)

    async def test_policy_changes_removals_reactivation_and_legacy_visibility(self):
        async with self.Session() as db:
            async def hit():
                return await local_results(db, self.viewer, 'Fixture Actor', 'people', 'movies_series', True)
            title = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie'))
            profile = await db.get(UserProfileData, self.user_id)
            title.attributes = {'runtime': 45, 'genres':[{'id':99}]}
            profile.excluded_categories = [99]
            await db.flush()
            self.assertIsNone(await hit())
            profile.excluded_categories = []
            profile.minimum_movie_runtime = 46
            await db.flush()
            self.assertIsNone(await hit())
            profile.minimum_movie_runtime = 30
            await db.flush()
            self.assertTrue(await hit())
            settings = await db.get(GlobalSettings, 1)
            settings.show_anime = False
            for attrs in ({'origin_countries':['JP'],'genres':[{'name':'Animation'}]},
                          {'source_active':False}, {'adult':True}):
                title.attributes = attrs
                await db.flush()
                self.assertIsNone(await hit())
            title.attributes = {}
            media = await db.get(Media, self.media_id)
            media.adult = True
            await db.flush()
            self.assertIsNone(await hit())
            media.adult = False
            credit = await db.scalar(select(CatalogueCredit).where(CatalogueCredit.role=='actor'))
            credit.attributes = {'source_active':False}
            await db.flush()
            self.assertIsNone(await hit())
            credit.attributes = {'principal':True}
            await db.flush()
            self.assertTrue(await hit())
            await db.delete(credit)
            await db.flush()
            self.assertIsNone(await hit())

    async def test_studio_release_reviewed_group_and_provider_miss(self):
        async with self.Session() as db:
            title = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie'))
            title.attributes = {'release_date':'2099-01-01','popularity':50}
            await db.flush()
            self.assertIsNone(await local_results(db,self.viewer,'Fixture Studio','studio','movies_series',False))
            title.attributes = {'release_date':'2000-01-01','popularity':50}
            studio = await db.get(CatalogueEntity, self.studio_id)
            studio.name = 'DC Comics'
            identity = await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==studio.id))
            identity.external_id = '9993'
            await db.flush()
            with patch.object(search.settings_store,'get_user_tmdb_key',AsyncMock(return_value='key')), \
                 patch.object(search.tmdb,'search_company',AsyncMock(return_value={'results':[]})) as remote:
                for term in ('DC', 'DC Comcis', 'DC Entertainment'):
                    response = await search.search_contributors(db,self.viewer,term,'studio','movies_series')
                    self.assertEqual([r['key'] for r in response['results']['studio']], ['tmdb:429'])
                remote.assert_not_awaited()
                empty = await search.search_contributors(db,self.viewer,'Unknown Studio','studio','movies_series')
                self.assertEqual(empty['results']['studio'], [])
                self.assertFalse(empty['verification_pending'])
                remote.assert_not_awaited()
                await search.search_contributors(db,self.viewer,'DC Comics','studio','movies_series',expand=True)
                self.assertEqual(remote.await_count, 1)

    async def test_multiword_person_and_studio_miss_stay_local_and_indexed(self):
        from core.local_contributor_search import name_query
        from migrations.versions import mt155_contributor_search_fast as fast_migration

        # Verify generated SQL avoids PG 16 {count} DESC full-index-scan traps and
        # impossible split_part lookups on multi-word queries.
        sql_text = name_query('people', 'all', 5, 'literal', False, False, multiword=True).text
        self.assertIn('lower(name) ~>=~ :term AND lower(name) ~<=~ :term', sql_text)
        self.assertIn('(work_count + 0) DESC', sql_text)
        self.assertIn('(game_work_count + 0) DESC', sql_text)
        self.assertNotIn('split_part', sql_text)

        def migrate_fast(conn):
            with Operations.context(MigrationContext.configure(conn)):
                fast_migration.upgrade()
                fast_migration.downgrade()
                fast_migration.upgrade()
        async with self.engine.begin() as conn:
            await conn.run_sync(migrate_fast)

        async with self.Session.begin() as db:
            title = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind == 'movie'))
            person = CatalogueEntity(kind='person', name='Robert Downey Jr', attributes={'known_for_department': 'Acting'})
            db.add(person)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=person.id, namespace='tmdb.person', external_id='900005', source='tmdb'))
            db.add(CatalogueCredit(work_id=title.id, contributor_id=person.id, provider='tmdb',
                role='actor', source_key='rdj', attributes={'popularity': 42.0}))
        self.assertGreater(await drain(self.Session), 0)

        self.viewer.games_access = True
        with patch.object(search.settings_store, 'get_user_tmdb_key', AsyncMock(side_effect=AssertionError())), \
             patch.object(search, 'discover_people', AsyncMock(side_effect=AssertionError())), \
             patch.object(search, 'discover_companies', AsyncMock(side_effect=AssertionError())), \
             patch.object(search.tmdb, 'search_company', AsyncMock(side_effect=AssertionError())):
            people_res = await self.client.get('/tracking/quick-search/contributors',
                params={'q': 'Robert Downey Jr.', 'kind': 'people', 'group_people': 'true', 'search_id': 'abcdefghijklmnop'})
            self.assertEqual(people_res.status_code, 200, people_res.text)
            self.assertEqual(people_res.json()['results']['people'][0]['name'], 'Robert Downey Jr')
            self.assertFalse(people_res.json()['verification_pending'])

            studio_res = await self.client.get('/tracking/quick-search/contributors',
                params={'q': 'Robert Downey Jr.', 'kind': 'studio', 'search_id': 'abcdefghijklmnop'})
            self.assertEqual(studio_res.status_code, 200, studio_res.text)
            self.assertEqual(studio_res.json()['results']['studio'], [])
            self.assertFalse(studio_res.json()['verification_pending'])
            self.assertFalse(studio_res.json()['section_pending']['studio'])

    async def test_popularity_changes_aliases_and_identity_merge(self):
        async with self.Session() as db:
            title = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie'))
            people = [CatalogueEntity(kind='person',name='Taylor '+last, attributes={})
                      for last in ('North','South')]
            db.add_all(people)
            await db.flush()
            db.add_all(CatalogueIdentity(entity_id=p.id, namespace='tmdb.person', external_id=str(p.id), source='tmdb')
                       for p in people)
            credits = [CatalogueCredit(work_id=title.id, contributor_id=p.id, provider='tmdb',
                role='actor', source_key=p.name, attributes={'popularity':i+1}) for i,p in enumerate(people)]
            db.add_all(credits)
            async def results(q='Taylor'):
                await db.flush()
                data = await local_results(db,self.viewer,q,'people','movies_series',True)
                return [r['name'] for r in data['results']['people']]
            self.assertEqual(await results(), ['Taylor South','Taylor North'])
            credits[0].attributes = {'popularity':90}
            self.assertEqual(await results(), ['Taylor North','Taylor South'])
            people[0].canonical_person_id = people[1].id
            self.assertEqual(await results('Taylor North'), ['Taylor South'])
            self.assertEqual(await results(), ['Taylor South'])

    async def test_first_response_respects_domains_visibility_and_legacy_adult(self):
        async with self.Session() as db:
            title = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie'))
            title.attributes = {'popularity':50, 'vote_count':800, 'release_date':'2020-01-01'}
            media = await db.get(Media, self.media_id)
            media.tmdb_id = 42
            game = CatalogueEntity(kind='game', name='Fixture Racer', attributes={'game_class':'game'})
            db.add(game)
            await db.flush()
            db.add_all([CatalogueIdentity(entity_id=title.id, namespace='tmdb.movie', external_id='42', source='tmdb'),
                        CatalogueIdentity(entity_id=game.id, namespace='igdb.game', external_id='60', source='igdb')])
            await db.commit()
            async def first(term, **params):
                res = await self.client.get('/tracking/quick-search/local', params={'q':term, **params})
                self.assertEqual(res.status_code, 200, res.text)
                self.assertIn('no-store', res.headers['cache-control'])
                return res.json()
            with patch.object(search.app_settings, 'local_screen_search_enabled', True), \
                 patch.object(search.app_settings, 'local_igdb_available', True):
                self.assertEqual((await first('Fi', games=False))['movie'][0]['id'], media.id)
                self.assertEqual((await first('Fixture Racer', screen=False))['game'][0]['igdb_id'], 60)
                self.assertEqual((await first('Fixture Actor',area='contributors'))['people'][0]['name'], 'Fixture Actor')
                self.assertFalse(any((await first('Fixture Actor',screen=False, area='contributors')).values()))
                self.assertEqual((await first('Fixture Actro',area='contributors'))['people'][0]['name'], 'Fixture Actor')
                self.assertEqual((await first('Fixtuer Racer', screen=False))['game'][0]['igdb_id'], 60)
                media.adult = True
                game.attributes = {'game_class':'game', 'is_erotic':True}
                await db.commit()
                self.assertFalse(any((await first('Fixture')).values()))

    async def test_surname_ranks_and_unapproved_game_domain(self):
        from fastapi import HTTPException
        self.viewer.games_access = False
        async with self.Session() as db:
            with self.assertRaises(HTTPException) as caught:
                await search.search_contributors(db,self.viewer,'Fixture','people','game')
            self.assertEqual(caught.exception.status_code,403)
            data = await search.search_contributors(db,self.viewer,'Actor','people','all',group_people=True)
            self.assertEqual(data['results']['people'][0]['name'],'Fixture Actor')
            self.assertNotIn('game_coverage',data)

    async def test_first_response_keeps_movie_and_series_ids_separate(self):
        from core.quick_local import prepare_search
        with self.assertNoLogs('core.quick_local', level='WARNING'):
            await prepare_search(self.Session)
        async with self.Session.begin() as db:
            movie = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie'))
            series = CatalogueEntity(kind='series', name='Fixture series',
                                     attributes={'popularity':80, 'first_air_date':'2020-12-01'})
            db.add(series)
            await db.flush()
            movie.attributes = {'popularity':80}
            media = await db.get(Media, self.media_id)
            media.tmdb_id, media.adult = 109, True
            for work in (movie, series):
                db.add(CatalogueIdentity(entity_id=work.id, namespace='tmdb.'+work.kind,
                                         external_id='109', source='tmdb'))
        with patch.object(search.app_settings, 'local_screen_search_enabled', True):
            res = await self.client.get('/tracking/quick-search/local', params={'q':'Fixture','games':False})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.json()['movie'], [])
            self.assertEqual(res.json()['series'][0]['title'], 'Fixture series')
            self.assertIsNone(res.json()['series'][0]['id'])

    async def test_pre_cutover_title_eligibility_and_local_typo_recovery(self):
        from core.browse import browse_page
        from core.catalog_search import browse_result_filters
        from core.game_local_browse import local_search
        from core.quick_local import game_cards, title_candidates
        from migrations.versions import mt156_screen_search_fast
        from models.base import MediaType

        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                mt156_screen_search_fast.upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)

        async with self.Session.begin() as db:
            async def add(kind, native, name, **attrs):
                work = CatalogueEntity(kind=kind, name=name, attributes=attrs)
                db.add(work)
                await db.flush()
                namespace = 'igdb.game' if kind == 'game' else 'tmdb.movie'
                db.add(CatalogueIdentity(entity_id=work.id, namespace=namespace,
                    external_id=str(native), source=namespace.split('.')[0]))

            await add('movie', 438631, 'Dune', popularity=87, vote_count=16289)
            await add('movie', 627150, 'Dune', popularity=.88, vote_count=3, runtime=81)
            await add('movie', 697620, 'Dune', popularity=1.18, vote_count=37, runtime=4)
            await add('movie', 881460, 'Planet Dune', popularity=2.3, vote_count=74)
            await add('movie', 32100, 'Fixture Odyssey', popularity=30)
            db.add(Media(title='Woman in the Dunes', media_type=MediaType.movie, tmdb_id=16672,
                         runtime=147, tmdb_data={'vote_count':571, 'popularity':4.8}))
            await add('game', 119133, 'Elden Ring', game_class='game', rating_count=2381)
            await add('game', 408334, 'Elden Ring Demake', game_class='game')
            await add('game', 206519, 'Elden Ring GB', game_class='game')
            await add('game', 381683, 'Elden Ring Seamless Co-op', game_class='mod')
            await add('game', 325591, 'Elden Ring Nightreign', game_class='game', rating_count=109)
            # The preview previously sorted native IDs as strings, so 100 beat 99.
            await add('game', 100, 'Arcade Racer II', game_class='game')
            await add('game', 99, 'Arcade Racer I', game_class='game')

        with patch.object(search.app_settings, 'local_screen_search_enabled', True), \
             patch('core.browse.remote_page', AsyncMock(side_effect=AssertionError('unexpected provider'))):
            async with self.Session() as db:
                async def titles(term, preview=False):
                    page = await browse_page(db, None, term=term, media_type='movie', page=1,
                        source='', show_anime=False, key='unused', genres=[], start=None, end=None,
                        status='', provider=None, region='US', sort='popular', preview=preview,
                        **browse_result_filters(None, None, surface='search'))
                    self.assertEqual(page['source'], 'local')
                    return [row['tmdb_id'] for row in page['results']]

                self.assertEqual(await titles('dune'), [438631, 16672, 627150])
                for preview in (True, False):
                    self.assertEqual(await titles('Fixtuer Odyssey', preview), [32100])
                rows = await title_candidates(db, 'elden ring', ('game',))
                quick = await game_cards(db, 'elden ring', rows, True)
                tied = await title_candidates(db, 'arcade racer', ('game',))
                tied_quick = await game_cards(db, 'arcade racer', tied, True)
                self.assertEqual([row['igdb_id'] for row in tied_quick], [99, 100])
            tied_full = await local_search(self.Session, 'arcade racer')
            self.assertEqual([row['external_id'] for row in tied_full], ['99', '100'])
            full = await local_search(self.Session, 'elden ring')
            self.assertEqual([int(row['external_id']) for row in full], [119133, 325591, 206519, 408334])
            self.assertEqual([row['igdb_id'] for row in quick], [119133, 325591, 206519, 408334])

    async def test_dirty_and_expired_studio_refresh_without_a_search(self):
        async with self.Session.begin() as db:
            title = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie'))
            title.attributes = {'popularity':80, 'release_date':'2099-12-01'}
        self.assertGreater(await drain(self.Session), 0)
        async with self.Session.begin() as db:
            self.assertEqual(await db.scalar(text('SELECT valid_until FROM contributor_rank WHERE entity_id=:id'),
                {'id':self.studio_id}), '2099-12-01')
            await db.execute(text("UPDATE contributor_rank SET valid_until='2000-01-01' WHERE entity_id=:id"),
                {'id':self.studio_id})
        self.assertEqual(await drain(self.Session), 1)
        self.assertEqual(await drain(self.Session), 0)
        async with self.Session.begin() as db:
            await db.execute(text("DELETE FROM catalogue_credits WHERE contributor_id=:id"), {'id':self.studio_id})
        self.assertGreater(await drain(self.Session), 0)
        async with self.Session() as db:
            self.assertIsNone(await db.scalar(text('SELECT facts FROM contributor_rank WHERE entity_id=:id'),
                {'id':self.studio_id}))

    async def test_browse_preview_uses_grid_filters_and_never_expands_a_miss(self):
        from dependencies import get_optional_user_or_api_key
        from routers.games import router
        self.app.include_router(router)
        self.app.dependency_overrides[get_optional_user_or_api_key] = lambda: self.viewer
        self.viewer.games_access = True
        async with self.Session.begin() as db:
            movie = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie'))
            movie.attributes = {'popularity':80, 'vote_average':8, 'genre_ids':[18], 'release_date':'2020-05-01'}
            media = await db.get(Media, self.media_id)
            media.tmdb_id = 42
            game = CatalogueEntity(kind='game', name='Fixture Racer',
                attributes={'game_class':'game','release_date':'2021-06-01', 'release_date_precision':'day'})
            db.add(game)
            await db.flush()
            db.add_all([CatalogueIdentity(entity_id=movie.id, namespace='tmdb.movie', external_id='42', source='tmdb'),
                        CatalogueIdentity(entity_id=game.id, namespace='igdb.game', external_id='60', source='igdb')])
        async def preview(games=False, **params):
            path = '/tracking/games/browse' if games else '/tracking/browse'
            res = await self.client.get(path, params={'q':'Fixture','preview':'true',**params})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertIn('no-store',res.headers['cache-control'])
            self.assertFalse(res.json().get('cursor'))
            return res.json()['results']
        with patch.object(search.app_settings,'local_screen_search_enabled',True), \
             patch.object(search.app_settings,'local_igdb_available',True), \
             patch('core.browse.remote_page',AsyncMock(side_effect=AssertionError())), \
             patch('core.game_browse.GameBrowse.page',AsyncMock(side_effect=AssertionError())):
            movie_card, = await preview(genres='18', min_score=7, window_target=24)
            self.assertEqual((movie_card['id'],movie_card['list_status']), (media.id,'completed'))
            self.assertTrue(movie_card['editorDeferred'])
            self.assertNotIn('entry',movie_card)
            self.assertNotIn('editor_library',movie_card)
            self.assertEqual((await preview(True))[0]['id'],game.id)
            self.assertEqual((await preview(True, q='Fixtuer Racer'))[0]['title'],'Fixture Racer')
            for params in ({'q':'Nonexistent'}, {'genres':'28'}, {'min_score':9}, {'start':'2022-01-01'},
                           {'unfiltered':True}, {'timeline':True}, {'provider':8}, {'page':2}):
                self.assertEqual(await preview(**params),[])
            for params in ({'q':'Nonexistent'},{'min_metacritic':75},{'timeline':True},{'start':'2022-01-01'}):
                self.assertEqual(await preview(True,**params),[])
            async with self.Session.begin() as db:
                (await db.get(Media,media.id)).adult = True
                (await db.get(CatalogueEntity,game.id)).attributes = {'game_class':'game','is_erotic':True}
            self.assertEqual(await preview(),[])
            self.assertEqual(await preview(True),[])
