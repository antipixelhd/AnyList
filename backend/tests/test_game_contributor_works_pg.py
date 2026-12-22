"""Real contributor routes: game identity, bounded paging and private projections."""
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select,delete

import test_contributor_details_pg as fixture
from dependencies import get_current_user_or_api_key
from models import User
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, CatalogueRelationship
from models.games import GameChildState, GameEntry


@unittest.skipUnless(fixture.fixture.URL, 'Requires explicit disposable statistics PostgreSQL')
class GameContributorTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_imdb_identity_does_not_wait_for_a_tmdb_profile_to_show_games(self):
        await self.seed(2)
        async with self.Session() as db:
            db.add_all([CatalogueIdentity(entity_id=self.person_id,namespace='imdb.person',external_id='nm1',source='imdb'),
                CatalogueIdentity(entity_id=self.person_id,namespace='tmdb.person',external_id='77',source='tmdb')])
            person=await db.get(CatalogueEntity,self.person_id)
            person.attributes={**person.attributes,'known_for_department':'Directing'}
            await db.commit()
        self.key_mock.return_value='fixture'
        with patch('core.tmdb.get_person_profile',AsyncMock(side_effect=AssertionError('Unrelated profile blocks games'))) as profile:
            result=await self.request('person',media_type='game',role='actor')
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(len(result.json()['works']),2)
            self.assertEqual(result.json()['game_person_status']['id'],'nm1')
            self.assertTrue(result.json()['game_person_status']['works_pending'])
            self.assertEqual(result.json()['primary_label'],'Voice Actor')
            staff=await self.request('person',media_type='game',role='staff')
            self.assertEqual(staff.status_code,200,staff.text)
            self.assertEqual(staff.json()['primary_label'],'Composer')
            profile.assert_not_awaited()

    async def test_saved_game_portfolio_rebuild_keeps_work_progress_hidden(self):
        from datetime import timedelta
        from core.game_imdb_bindings import BINDING_REVISION
        from core.game_imdb_enrichment import now, status
        from core.game_imdb_person import COMPONENT, CREDIT_POLICY_VERSION, JOB, VERSION, view
        from models.catalogue import MetadataSnapshot
        from routers.games import approved_router

        games, _, _ = await self.seed(1)
        self.app.include_router(approved_router, prefix='/tracking/games')
        async with self.Session() as db:
            db.add_all([
                CatalogueIdentity(entity_id=self.person_id, namespace='imdb.person', external_id='nm1', source='imdb'),
                MetadataSnapshot(provider='imdb', kind=BINDING_REVISION, external_id='current',
                    coverage={'revision':'new'}),
                MetadataSnapshot(provider='imdb', kind=JOB, external_id='nm1', entity_id=self.person_id,
                    coverage={'complete':True}, expires_at=now()+timedelta(days=1)),
                MetadataSnapshot(provider='imdb', kind=COMPONENT, external_id='nm1', entity_id=self.person_id,
                    payload={'generation':'saved'}, fetched_at=now(), coverage={
                        'source_complete':True, 'person_version':VERSION, 'credit_policy_version':CREDIT_POLICY_VERSION,
                        'binding_revision':'old', 'projection_revision':'saved', 'unmapped_games':0}),
            ])
            await db.commit()
            idle_state = await status(db, 'nm1', kind=JOB)
        response = await self.request('person', media_type='game', role='actor')
        self.assertEqual(response.status_code, 200, response.text)
        page = response.json()
        self.assertEqual([work['id'] for work in page['works']], [games[0].id])
        state = page['game_person_status']
        self.assertTrue(state['pending'])
        self.assertFalse(state['works_pending'])

        async with self.Session() as db:
            job = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind==JOB))
            self.assertTrue(job.payload['projection_only'])
            concurrent = await view(db, 'nm1', state=idle_state, check_mapping=True)
            self.assertTrue(concurrent['pending'])
            self.assertFalse(concurrent['works_pending'])
            self.assertIsNone(await db.scalar(select(MetadataSnapshot.id).where(MetadataSnapshot.kind=='game_bulk')))
            db.add(MetadataSnapshot(provider='anylist', kind='game_bulk', external_id=f'{self.person_id}:actor',
                entity_id=self.person_id, coverage={'source_complete':False}))
            await db.commit()
        response = await self.client.get('/tracking/games/people/nm1/imdb', params={'work_id':games[0].id})
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()
        self.assertTrue(state['pending'])
        self.assertFalse(state['works_pending'])
        self.assertEqual(state['works_current'], 1)

    async def test_compilation_credits_qualify_in_index_and_portfolio(self):
        games,_,_=await self.seed(1)
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,games[0].id)
            work.attributes={**work.attributes,'game_class':'bundle'};await db.commit()
            from models.catalogue import ContributorSearch
            index=await db.get(ContributorSearch,self.person_id)
            self.assertGreaterEqual(index.game_actor_count,1)
        result=await self.request(media_type='game')
        self.assertEqual(result.status_code,200)
        self.assertIn(games[0].id,{row['id'] for row in result.json()['works']})

    async def test_studio_collapses_verified_bundle_before_paging_and_retains_trackable_compilations(self):
        from datetime import timedelta
        from importlib import import_module
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from core import catalogue
        from core import game_discovery, steam_targets
        from core.game_bulk import queue_metadata
        from core.catalogue_providers import CatalogueProviders
        from core.game_edition_sources import BUNDLE_ALIAS
        from core.game_imdb_enrichment import now
        from models.catalogue import MetadataSnapshot
        from test_game_edition_sources_pg import enhanced as enhanced_metadata

        _, _, company = await self.seed(24)
        async with self.Session() as db:
            release = {'release_date':'2025-03-04'}
            enhanced = CatalogueEntity(kind='game', name='Fixture Enhanced', attributes={**release,
                'game_class':'expanded_game', 'igdb_id':'334254'})
            duplicate = CatalogueEntity(kind='game', name=enhanced.name, attributes={**release,'game_class':'bundle'})
            halo = CatalogueEntity(kind='game', name='Halo: The Master Chief Collection',
                attributes={'game_class':'bundle','release_date':'2014-11-11'})
            db.add_all([enhanced,duplicate,halo]);await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=enhanced.id,namespace='igdb.game',external_id='334254',source='igdb'),
                CatalogueIdentity(entity_id=duplicate.id,namespace='igdb.game',external_id='334647',source='igdb'),
                CatalogueIdentity(entity_id=duplicate.id,namespace='steam.app',external_id='3240220',source='igdb'),
                CatalogueCredit(work_id=enhanced.id,contributor_id=company,provider='igdb',source_key='enhanced',role='developer'),
                CatalogueCredit(work_id=duplicate.id,contributor_id=company,provider='igdb',source_key='bundle',role='publisher'),
                CatalogueCredit(work_id=halo.id,contributor_id=company,provider='igdb',source_key='collection',role='publisher'),
            ])
            await db.flush()
            # Company acquisition uses this queue for cold titles after credit publication.
            await queue_metadata(db,company,'studio')
            job = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='igdb',
                MetadataSnapshot.kind=='game',MetadataSnapshot.external_id=='334254'))
            self.assertIsNotNone(job.next_attempt_at)
            job.fetched_at, job.expires_at, job.next_attempt_at = now(), now()+timedelta(days=5), None
            await db.commit()
            enhanced_id, duplicate_id, halo_id = enhanced.id, duplicate.id, halo.id

        key = f'catalogue:{company}'
        before = (await self.request('studio',key,media_type='game')).json()
        self.assertEqual(before['total'],27)

        def queue_existing(connection):
            with Operations.context(MigrationContext.configure(connection)):
                import_module('migrations.versions.mt103_works_bundle_evidence').upgrade()

        async with self.engine.begin() as connection:
            await connection.run_sync(queue_existing)
        providers = CatalogueProviders()
        edition = enhanced_metadata()
        providers.igdb = AsyncMock(side_effect=lambda endpoint, query:
            [] if endpoint == 'characters' else [edition, {'id':98077,'name':'Premium','game_type':{'id':3},
                'version_parent':1020}] if 'where bundles=' in query else [edition])
        async with self.Session() as db:
            job = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='igdb',
                MetadataSnapshot.kind=='game',MetadataSnapshot.external_id=='334254'))
            self.assertIsNotNone(job.next_attempt_at)
            self.assertIsNone(job.expires_at)
            with patch.object(providers,'validate'):
                refreshed = await catalogue.refresh_metadata(db,providers,'igdb','game','334254',
                    expected_entity_id=enhanced_id)
            self.assertEqual(refreshed['status'],'updated')

        response = await self.request('studio',key,media_type='game')
        self.assertEqual(response.status_code,200,response.text)
        first = response.json()
        second = (await self.request('studio',key,media_type='game',page=2,cursor=first['next_cursor'])).json()
        rows = {row['id']:row for row in first['works'] + second['works']}
        self.assertEqual((first['known_works'],first['total'],len(rows)),(26,26,26))
        self.assertNotIn(enhanced_id,rows)
        self.assertIn(halo_id,rows)
        self.assertEqual(rows[duplicate_id]['roles'],['Developer','Publisher'])

        async with self.Session() as db:
            work = await db.get(CatalogueEntity,enhanced_id)
            self.assertEqual(work.attributes[BUNDLE_ALIAS]['work_id'],duplicate_id)
            self.assertEqual(await steam_targets.work_map(db,['3240220']), {'3240220':duplicate_id})
            search_rows = [
                {'external_id':'334254','name':'Fixture Enhanced','game_class':'expanded_game'},
                {'external_id':'334647','name':'Fixture Enhanced','game_class':'bundle'},
            ]
            with patch.object(game_discovery,'candidates',AsyncMock(return_value=search_rows)):
                search = await game_discovery.search(db,'Fixture Enhanced')
            self.assertEqual([(row['id'],row['igdb_id']) for row in search['results']],[(duplicate_id,334647)])
            search_rows[1]['is_erotic'] = True
            with patch.object(game_discovery,'candidates',AsyncMock(return_value=search_rows)):
                self.assertEqual((await game_discovery.search(db,'Fixture Enhanced'))['results'],[])
            db.add(GameEntry(user_id=self.viewer.id,work_id=duplicate_id,status='playing'))
            await db.execute(delete(CatalogueCredit).where(CatalogueCredit.work_id==duplicate_id,
                CatalogueCredit.contributor_id==company))
            await db.commit()
        listed = (await self.request('studio',key,media_type='game',list_scope='in')).json()
        self.assertEqual(listed['list_count'],2)
        self.assertIn(duplicate_id,{row['id'] for row in listed['works']})
        self.assertNotIn(enhanced_id,{row['id'] for row in listed['works']})

        async with self.Session() as db:
            bundle = await db.get(CatalogueEntity,duplicate_id)
            bundle.attributes={**bundle.attributes,'mobile_only':True}
            await db.commit()
        visible = (await self.request('studio',key,media_type='game')).json()
        self.assertIn(enhanced_id,{row['id'] for row in visible['works']})
        self.assertNotIn(duplicate_id,{row['id'] for row in visible['works']})

    async def asyncSetUp(self):
        await fixture.ContributorDetailsTests.asyncSetUp(self)
        async with self.Session() as db:
            viewer = await db.get(User, self.user_id)
            viewer.games_access = True
            await db.commit()
            self.viewer = viewer
    asyncTearDown = fixture.ContributorDetailsTests.asyncTearDown
    request = fixture.ContributorDetailsTests.request

    async def seed(self, count=30):
        async with self.Session() as db:
            alias = CatalogueEntity(kind='person', name='Verified alias', canonical_person_id=self.person_id)
            company = CatalogueEntity(kind='organization', name='Game company', image_url='https://example.test/company.jpg')
            db.add_all([alias, company]); await db.flush()
            games = [CatalogueEntity(kind='game', name=f'Game {i:03}', image_url='https://example.test/cover.jpg',
                attributes={'game_class': 'game', 'release_date': f'{2000+i}-01-01',
                    'artwork':['https://images.igdb.com/igdb/image/upload/t_thumb/ar123.jpg'], 'source_payload': 'large '*1000}) for i in range(count)]
            db.add_all(games); await db.flush()
            for i, game in enumerate(games):
                db.add_all([CatalogueCredit(work_id=game.id, contributor_id=alias.id if i % 2 else self.person_id,
                    provider='wikidata', source_key=f'voice-{i}', role='voice_actor', role_label='Voice actor',
                    character_label=f'Character {i}', attributes={'statement': 'evidence '*1000}),
                    CatalogueCredit(work_id=game.id, contributor_id=company.id, provider='igdb',
                    source_key=f'developer-{i}', role='developer')])
            db.add(CatalogueCredit(work_id=games[0].id, contributor_id=self.person_id,
                provider='wikidata', source_key='composer', role='composer'))
            db.add(GameEntry(user_id=self.user_id, work_id=games[0].id, status='completed', score=9, notes='private game note'))
            await db.commit()
            return games, alias.id, company.id

    async def test_complete_paging_aliases_and_domain_boundaries_without_editor_seeds(self):
        games, alias, company = await self.seed()
        first = await self.request(media_type='game')
        self.assertEqual(first.status_code, 200, first.text)
        one = first.json()
        two = (await self.request(media_type='game', page=2, cursor=one['next_cursor'], source='local')).json()
        self.assertEqual((one['known_works'], one['total'], one['list_count']), (30, 30, 1))
        self.assertEqual((len(one['works']), len(two['works'])), (24, 6))
        works = one['works'] + two['works']
        self.assertEqual([row['id'] for row in works], [g.id for g in reversed(games)])
        self.assertTrue(all(row['href'] == f'/games/{row["id"]}' and row['entry'] is None for row in works))
        self.assertNotIn('private game note', first.text + str(two))
        self.assertNotIn('source_payload', first.text)
        self.assertNotIn('statement', first.text)
        self.assertEqual(works[-1]['score'], 9)
        self.assertEqual(works[0]['backdrop'], 'https://images.igdb.com/igdb/image/upload/t_thumb/ar123.jpg')
        self.assertEqual((await self.request(media_type='all')).json()['works'][0]['type'], 'movie')
        self.assertEqual((await self.request('actor', f'catalogue:{alias}', media_type='game')).json()['known_works'], 30)
        staff = (await self.request('staff', media_type='game')).json()
        self.assertEqual([row['roles'] for row in staff['works']], [['Composer']])
        studio = (await self.request('studio', f'catalogue:{company}', media_type='game')).json()
        self.assertEqual((studio['known_works'], studio['roles']), (30, ['Developer']))
        self.assertIsNone(studio['banner'], 'An opaque JPEG must not become a recolored square banner')
        movies = await self.request('studio', f'catalogue:{company}', media_type='all')
        self.assertEqual(movies.status_code, 200, movies.text)
        self.assertEqual(movies.json()['works'], [])

    async def test_private_counts_status_and_anonymous_projection(self):
        await self.seed(3)
        listed = (await self.request(media_type='game', list_scope='in', status='completed')).json()
        self.assertEqual((listed['total'], listed['list_count'], len(listed['works'])), (1, 1, 1))
        self.assertEqual((await self.request(media_type='game', status='playing')).json()['total'], 0)
        async with self.Session() as db:
            other = User(email='other-game@example.test', username='other-game', api_key='other-game-key', games_access=True)
            db.add(other); await db.commit(); self.viewer = other
        other = (await self.request(media_type='game')).json()
        self.assertEqual(other['list_count'], 0)
        self.assertTrue(all(row['score'] is None and row['list_status'] is None for row in other['works']))
        self.viewer = None
        self.app.dependency_overrides[get_current_user_or_api_key] = lambda: self.viewer
        response = await self.request(media_type='game')
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((await self.request(media_type='game', list_scope='in')).status_code, 401)

    async def test_staff_verified_expansion_membership_retained_data_and_ports(self):
        games, _, _ = await self.seed(2)
        async with self.Session() as db:
            expansion = CatalogueEntity(kind='game', name='Expansion', attributes={'game_class': 'expansion'})
            port = CatalogueEntity(kind='game', name='Platform port', attributes={'game_class': 'port'})
            excluded = [CatalogueEntity(kind='game', name=kind, attributes={'game_class': kind}) for kind in ('dlc','pack','update','unknown','mod')]
            retired = CatalogueEntity(kind='game', name='Retired credit', attributes={'game_class': 'game'})
            db.add_all([expansion, port, retired, *excluded]); await db.flush()
            db.add_all([CatalogueRelationship(source_id=expansion.id, target_id=games[0].id, relation='expansion', provider='igdb'),
                CatalogueRelationship(source_id=port.id, target_id=games[1].id, relation='port', provider='igdb')])
            for game in [expansion, port, retired, *excluded]:
                db.add(CatalogueCredit(work_id=game.id, contributor_id=self.person_id, provider='wikidata',
                    source_key=f'content-{game.id}', role='composer', character_label=game.name,
                    attributes={'source_active': False} if game is retired else {}))
            base = await db.scalar(select(GameEntry).where(GameEntry.work_id == games[0].id))
            child = GameChildState(user_id=self.user_id, work_id=expansion.id, base_work_id=games[0].id,
                base_entry_id=base.id, status='paused', score=7)
            db.add(child); await db.commit(); child_id = child.id
        data = (await self.request('staff',media_type='game')).json()
        self.assertEqual(data['known_works'], 3)
        by_id = {row['id']: row for row in data['works']}
        self.assertEqual(by_id[expansion.id]['list_status'], 'paused')
        self.assertIn('Composer',by_id[expansion.id]['roles'])
        self.assertIn('Composer',by_id[games[1].id]['roles'])
        self.assertEqual(data['list_count'], 2)
        async with self.Session() as db:
            child = await db.get(GameChildState, child_id); child.base_entry_id = None
            await db.commit()
        data = (await self.request('staff',media_type='game', list_scope='in')).json()
        self.assertEqual((data['list_count'], data['total']), (1, 1))
        async with self.Session() as db:
            relation=await db.scalar(select(CatalogueRelationship).where(
                CatalogueRelationship.source_id==expansion.id,CatalogueRelationship.relation=='expansion'))
            relation.attributes={'source_active':False};await db.commit()
        data=(await self.request('staff',media_type='game')).json()
        self.assertEqual(data['known_works'],2)
        self.assertNotIn(expansion.id,[row['id'] for row in data['works']])

    async def test_actor_child_credits_group_by_parent_without_duplicate_main_entries(self):
        games,_,_=await self.seed(3)
        async with self.Session() as db:
            # This actor has no direct participation on the third main game.
            await db.execute(delete(CatalogueCredit).where(CatalogueCredit.work_id==games[2].id))
            children=[CatalogueEntity(kind='game',name=title,attributes={'game_class':kind}) for title,kind in
                [('Main update','update'),('Main DLC','dlc'),('Already credited expansion','expansion'),('Ambiguous child','update')]]
            db.add_all(children);await db.flush()
            for child,parent in zip(children,[games[2],games[2],games[0],games[2]]):
                db.add(CatalogueRelationship(source_id=child.id,target_id=parent.id,relation=child.attributes['game_class'],provider='igdb'))
                db.add(CatalogueCredit(work_id=child.id,contributor_id=self.person_id,provider='imdb',
                    scope='person',source_key=f'child-{child.id}',role='actor',character_label=child.name))
            db.add(CatalogueRelationship(source_id=children[3].id,target_id=games[1].id,relation='update',provider='igdb'))
            db.add(GameEntry(user_id=self.user_id,work_id=games[2].id,status='playing',score=8))
            await db.commit()
        data=(await self.request(media_type='game')).json()
        self.assertEqual((data['total'],data['list_count']),(3,2))
        works={row['id']:row for row in data['works']}
        added=works[games[2].id]
        self.assertEqual(added['href'],f'/games/{games[2].id}')
        self.assertEqual((added['title'],added['score'],added['list_status']),('Game 002',8,'playing'))
        self.assertEqual(added['credit_sources'],[{'kind':'dlc','title':'Main DLC'},{'kind':'update','title':'Main update'}])
        self.assertEqual(added['characters'],['Main DLC','Main update'])
        self.assertNotIn('credit_sources',works[games[0].id])
        self.assertNotIn('Ambiguous child',str(data))

    async def test_actor_expansion_uses_own_identity_and_child_state(self):
        games,alias,_=await self.seed(3)
        async with self.Session() as db:
            await db.execute(delete(CatalogueCredit).where(CatalogueCredit.work_id==games[2].id))
            expansion=CatalogueEntity(kind='game',name='Lies of P: Overture',image_url='https://example.test/overture.jpg',
                attributes={'game_class':'expansion','release_date':'2025-06-05'})
            orphan=CatalogueEntity(kind='game',name='Unverified expansion',attributes={'game_class':'expansion'})
            db.add_all([expansion,orphan]);await db.flush()
            db.add(CatalogueRelationship(source_id=expansion.id,target_id=games[2].id,relation='expansion',provider='igdb'))
            for work in (expansion,orphan):
                db.add(CatalogueCredit(work_id=work.id,contributor_id=alias,provider='imdb',scope='person',
                    source_key=f'expansion-{work.id}',role='voice_actor',character_label='Lumacchio'))
            parent=GameEntry(user_id=self.user_id,work_id=games[2].id,status='playing',score=8)
            db.add(parent);await db.flush()
            db.add(GameChildState(user_id=self.user_id,work_id=expansion.id,base_work_id=games[2].id,
                base_entry_id=parent.id,status='completed',score=9))
            await db.commit()
        data=(await self.request(media_type='game')).json()
        self.assertEqual((data['total'],data['list_count']),(3,2))
        works={row['id']:row for row in data['works']}
        self.assertNotIn(games[2].id,works)
        self.assertNotIn(orphan.id,works)
        added=works[expansion.id]
        self.assertEqual((added['title'],added['href'],added['release_date']),
            ('Lies of P: Overture',f'/games/{expansion.id}','2025-06-05'))
        self.assertEqual((added['poster'],added['base_work_id'],added['game_class']),
            ('https://example.test/overture.jpg',games[2].id,'expansion'))
        self.assertEqual((added['list_status'],added['score'],added['characters']),('completed',9,['Lumacchio']))
        self.assertNotIn('credit_sources',added)
        self.assertTrue(added['base_listed'])
        async with self.Session() as db:
            await db.delete(await db.get(GameEntry,parent.id));await db.commit()
        unlisted=(await self.request(media_type='game')).json()
        hidden=next(row for row in unlisted['works'] if row['id']==expansion.id)
        self.assertFalse(hidden['base_listed'])
        self.assertIsNone(hidden['list_status'])
        self.assertIsNone(hidden['score'])
        async with self.Session() as db:
            db.add(GameEntry(user_id=self.user_id,work_id=games[2].id,status='planning'))
            await db.commit()
        available=(await self.request(media_type='game')).json()
        ready=next(row for row in available['works'] if row['id']==expansion.id)
        self.assertTrue(ready['base_listed'])
        self.assertIsNone(ready['list_status'])
        # A direct base-game credit, including one on the canonical person,
        # still suppresses the alias's expansion credit on the works page.
        async with self.Session() as db:
            db.add(CatalogueCredit(work_id=games[2].id,contributor_id=self.person_id,provider='imdb',
                source_key='base-participation',role='actor'))
            await db.commit()
        updated=(await self.request(media_type='game')).json()
        self.assertEqual({row['id'] for row in updated['works']},{g.id for g in games})

    async def test_continuations_bind_scope_and_restart_when_collection_changes(self):
        await self.seed()
        first = (await self.request(media_type='game')).json()
        cursor = first['next_cursor']
        self.assertEqual((await self.request('staff', media_type='game', cursor=cursor)).status_code, 422)
        self.assertEqual((await self.request(media_type='game', list_scope='in', cursor=cursor)).status_code, 422)
        self.assertEqual((await self.request(media_type='game', cursor='[]')).status_code, 422)
        async with self.Session() as db:
            game = CatalogueEntity(kind='game', name='New verified work', attributes={'game_class':'game'})
            db.add(game); await db.flush()
            db.add(CatalogueCredit(work_id=game.id, contributor_id=self.person_id, provider='wikidata', source_key='new', role='actor'))
            await db.commit()
        self.assertEqual((await self.request(media_type='game', cursor=cursor)).status_code, 409)
        self.assertEqual((await self.request(media_type='game')).json()['total'], 31)

    async def test_actor_crew_and_company_portfolios_exclude_dlc_before_counts_and_paging(self):
        games, _, company = await self.seed(2)
        async with self.Session() as db:
            expansion = CatalogueEntity(kind='game', name='Verified expansion', attributes={'game_class':'expansion'})
            orphan = CatalogueEntity(kind='game', name='Unverified expansion', attributes={'game_class':'expansion'})
            extras = [CatalogueEntity(kind='game', name=f'Add-on {i}', attributes={'game_class':kind})
                for i, kind in enumerate(('dlc','pack','update','mod','unknown') * 6)]
            db.add_all([expansion, orphan, *extras]); await db.flush()
            db.add(CatalogueRelationship(source_id=expansion.id, target_id=games[0].id,
                relation='expansion', provider='igdb'))
            for work in [*games, expansion, orphan, *extras]:
                for contributor, role in ((self.person_id,'voice_actor'), (self.person_id,'composer'), (company,'developer')):
                    db.add(CatalogueCredit(work_id=work.id, contributor_id=contributor, provider='igdb',
                        source_key=f'portfolio-{work.id}-{role}', role=role))
            await db.commit()
        expected = {games[0].id, games[1].id, expansion.id}
        for kind, contributor in (('actor',self.person_id), ('staff',self.person_id), ('studio',company)):
            with self.subTest(kind=kind):
                response = await self.request(kind, f'catalogue:{contributor}', media_type='game')
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()
                count=2 if kind=='actor' else 3
                self.assertEqual((data['known_works'], data['total'], data['has_more']), (count,count,False))
                self.assertEqual({row['id'] for row in data['works']}, expected-{expansion.id} if kind=='actor' else expected)
                self.assertEqual(data['list_count'], 1)
                self.assertIsNone(data['next_cursor'])

    async def test_profile_enrichment_does_not_fetch_movie_filmography_or_import(self):
        from models import Media
        from models.base import MediaType
        from models.catalogue import CatalogueIdentity
        await self.seed(2)
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='77', source='tmdb'))
            db.add(Media(title='Legacy person', media_type=MediaType.person, tmdb_id=77,
                tmdb_data={'birthday':'1970-01-01','combined_credits':{'cast':[{'id':i,'title':'Filmography fixture'} for i in range(5000)]}}))
            await db.commit()
            before = await db.scalar(select(func.count()).select_from(CatalogueEntity))
        self.key_mock.return_value = 'fixture'
        with patch('core.tmdb.get_person', AsyncMock(side_effect=AssertionError('filmography fan-out'))) as full, \
             patch('core.tmdb.get_person_profile', AsyncMock(return_value={'id':77, 'name':'Profile', 'biography':'Verified biography'})) as profile:
            data = (await self.request(media_type='game')).json()
            self.assertEqual(data['description'], 'Verified biography')
            self.assertEqual(data['birthday'], '1970-01-01')
            self.assertNotIn('Filmography fixture', str(data))
            full.assert_not_awaited(); profile.assert_awaited_once()
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueEntity)), before)

    async def test_game_contributor_previews_do_not_expose_restricted_works(self):
        from routers.sharing import router
        from core import share_preview
        await self.seed()
        self.app.include_router(router)
        path=f'/actors/catalogue:{self.person_id}?media_type=game'
        with patch.object(share_preview,'fetch_image',AsyncMock()) as fetch:
            for endpoint in ('metadata','image'):
                response=await self.client.get(f'/sharing/{endpoint}',params={'path':path})
                self.assertEqual(response.status_code,403,response.text)
                self.assertNotIn('Known games',response.text)
            fetch.assert_not_awaited()

    async def test_imdb_person_component_is_game_only_and_reads_never_fetch_its_connection(self):
        from models.catalogue import CatalogueIdentity,MetadataSnapshot
        from core.game_imdb_person import COMPONENT
        await self.seed(2)
        async with self.Session() as db:
            person=await db.get(CatalogueEntity,self.person_id)
            person.description=None
            person.attributes={}
            db.add(CatalogueIdentity(entity_id=self.person_id,namespace='imdb.person',external_id='nm1',source='tmdb'))
            db.add(MetadataSnapshot(provider='imdb',kind=COMPONENT,external_id='nm1',entity_id=self.person_id,
                payload={'profile':{'biography':'Restricted game biography','birthday':'1970-01-01'}},
                coverage={'source_complete':True,'state':'partial','unmapped_games':7}))
            await db.commit()
        with patch('core.game_imdb_source.IMDbGameSource.credits',AsyncMock()) as source:
            game=await self.request(media_type='game')
            self.assertEqual(game.status_code,200,game.text)
            self.assertEqual(game.json()['description'],'Restricted game biography')
            self.assertTrue(game.json()['game_person_status']['pending'])
            self.assertNotIn('profile',game.json()['game_person_status'])
            self.viewer.games_access=False
            denied=await self.request(media_type='game')
            self.assertEqual(denied.status_code,403)
            public=await self.request(media_type='movie')
            self.assertEqual(public.status_code,200,public.text)
            self.assertNotIn('Restricted game biography',public.text)
            self.assertIsNone(public.json()['game_person_status'])
            source.assert_not_awaited()

    async def test_pending_coverage_is_status_data_without_a_permanent_portfolio_warning(self):
        from core.game_imdb_person import VERSION
        await self.seed(2)
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='imdb.person',
                external_id='nm1', source='tmdb'))
            await db.commit()
        state = {'id': 'nm1', 'pending': False, 'complete': True, 'mapping': {
            'source_complete': True, 'person_version': VERSION, 'state': 'partial',
            'role_coverage': {'actor': {'source': 2, 'unmapped': 0},
                'staff': {'source': 2, 'unmapped': 1}}}}
        # Import bulk admission before patching its provider dependency. Otherwise
        # a lazy import can retain the person mock for the rest of the shard.
        with patch('core.game_bulk.request', new_callable=AsyncMock) as bulk, \
                patch('core.game_imdb_enrichment.request', AsyncMock(return_value={'pending': False})), \
                patch('core.game_imdb_person.view', AsyncMock(return_value=state)):
            actor = await self.request(media_type='game')
            self.assertEqual(actor.status_code, 200, actor.text)
            self.assertIsNone(actor.json()['notice'])
            staff = await self.request('staff', media_type='game')
            self.assertEqual(staff.status_code, 200, staff.text)
            self.assertIsNone(staff.json()['notice'])
            self.assertEqual(staff.json()['game_person_status']['mapping']['role_coverage']['staff']['unmapped'],1)
            state.update(pending=True, complete=False)
            self.assertIsNone((await self.request(media_type='game')).json()['notice'])
            bulk.assert_awaited_once()

    async def test_title_roles_take_display_precedence_over_sparse_person_connection_evidence(self):
        games,_,_=await self.seed(2)
        async with self.Session() as db:
            db.add(CatalogueCredit(work_id=games[0].id,contributor_id=self.person_id,provider='imdb',
                source_key='person-evidence',role='actor',role_label='Actor',scope='person',
                attributes={'imdb_person_evidence':True,'source_active':True}))
            await db.commit()
        result=(await self.request(media_type='game')).json()
        self.assertEqual(result['roles'],['Voice actor'])
        self.assertTrue(all(row['roles']==['Voice actor'] for row in result['works']))
        async with self.Session() as db:
            # If title evidence is withdrawn, participation remains visible
            # with unknown voice/character details from the person connection.
            detailed=await db.scalar(select(CatalogueCredit).where(CatalogueCredit.work_id==games[0].id,
                CatalogueCredit.role=='voice_actor'))
            detailed.attributes={'source_active':False};await db.commit()
        result=(await self.request(media_type='game')).json()
        self.assertIn('Actor',result['roles'])
        self.assertEqual(next(row for row in result['works'] if row['id']==games[0].id)['characters'],[])
