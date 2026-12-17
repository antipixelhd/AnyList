"""Verified empty controls use compact evidence and respect Games approval."""
import unittest
import re
from datetime import timedelta
from unittest.mock import AsyncMock,patch

from sqlalchemy import event,func,select

import test_statistics_pg as database
import test_game_contributor_works_pg as fixture
from core import contributor_evidence as evidence
from core.contributor_availability import movie_job, saved_person_tabs, saved_studio_tabs
from core.game_imdb_enrichment import now
from core.game_imdb_person import JOB,COMPONENT,VERSION as PERSON_VERSION
from core.game_credit_roles import CREDIT_POLICY_VERSION
from core.game_person_identity import VERSION as IDENTITY_VERSION
from dependencies import get_optional_user_or_api_key
from models.catalogue import CatalogueEntity,CatalogueIdentity,CatalogueCredit,MetadataSnapshot,ContributorEvidence


@unittest.skipUnless(database.URL,'Requires explicit disposable PostgreSQL')
class AvailabilityDatabaseTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.GameContributorTests.asyncSetUp
    asyncTearDown=fixture.GameContributorTests.asyncTearDown

    async def person(self,*,tmdb=True,imdb=True):
        async with self.Session() as db:
            entity=CatalogueEntity(kind='person',name='Availability person');db.add(entity);await db.flush()
            if tmdb:db.add(CatalogueIdentity(entity_id=entity.id,namespace='tmdb.person',external_id='777',source='tmdb'))
            if imdb:db.add(CatalogueIdentity(entity_id=entity.id,namespace='imdb.person',external_id='nm777',source='tmdb'))
            await db.commit();return entity.id

    async def read(self,entity,kind='actor'):
        return await self.client.get(f'/tracking/contributors/{kind}/catalogue:{entity}/availability')

    async def person_cache(self,entity,*,unmapped=0,legacy=False):
        async with self.Session() as db:
            from core.game_imdb_bindings import revision
            coverage={'source_complete':True,'state':'mapped','person_version':PERSON_VERSION}
            coverage['binding_revision']=await revision(db)
            if not legacy:
                coverage['credit_policy_version']=CREDIT_POLICY_VERSION
                coverage['role_coverage']={kind:{'source':unmapped,'unmapped':unmapped} for kind in ('actor','staff')}
            db.add_all([MetadataSnapshot(provider='imdb',kind=JOB,external_id='nm777',entity_id=entity,
                coverage={'complete':True,'state':'complete'},expires_at=now()+timedelta(days=1)),
                MetadataSnapshot(provider='imdb',kind=COMPONENT,external_id='nm777',entity_id=entity,
                    coverage=coverage,payload={'raw':'LARGE_PERSON_EVIDENCE '*50000,
                        'identity_bridge':{'version':IDENTITY_VERSION,'state':'unresolved','next_check_at':(now()+timedelta(days=1)).isoformat()}},
                    fetched_at=now(),expires_at=now()+timedelta(days=1))])
            await db.commit()

    async def test_background_admission_is_shared_and_reads_never_fetch_providers(self):
        entity=await self.person()
        with patch('core.tmdb.get_person',AsyncMock(side_effect=AssertionError('provider on read'))) as tmdb, \
             patch('core.game_imdb_source.IMDbGameSource.credits',AsyncMock(side_effect=AssertionError('provider on read'))) as imdb:
            for _ in range(2):
                response=await self.read(entity);self.assertEqual(response.status_code,200,response.text)
                self.assertEqual(response.json()['domains'],{'movie':'unknown','series':'unknown','game':'unknown'})
                self.assertTrue(response.json()['pending'])
            tmdb.assert_not_awaited();imdb.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(ContributorEvidence)),1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(MetadataSnapshot).where(MetadataSnapshot.kind==JOB)),1)

    async def test_complete_role_specific_sources_enable_only_meaningful_choices_and_skip_raw_payloads(self):
        entity=await self.person();await self.person_cache(entity)
        key,config=movie_job('actor',777)
        async with self.Session() as db:
            db.add(ContributorEvidence(kind=key[0],native_id=key[1],variant=key[2],config=config,
                expires_at=now()+timedelta(days=1),payload={'domain_availability':{
                    'actor':{'movie':'available','series':'empty'},'staff':{'movie':'empty','series':'available'}},'raw':'LARGE_MOVIE_EVIDENCE '*50000}))
            await db.commit()
        statements=[]
        def record(conn,cursor,statement,parameters,context,many):statements.append(statement)
        event.listen(self.engine.sync_engine,'before_cursor_execute',record)
        try:
            actor=await self.read(entity);staff=await self.read(entity,'staff')
        finally:event.remove(self.engine.sync_engine,'before_cursor_execute',record)
        self.assertEqual(actor.json()['domains'],{'movie':'available','series':'empty','game':'empty'})
        self.assertEqual(staff.json()['domains'],{'movie':'empty','series':'available','game':'empty'})
        self.assertFalse(actor.json()['pending'])
        self.assertEqual(actor.headers['cache-control'],'private, no-store')
        self.assertNotIn('LARGE_',actor.text+staff.text)
        # JSON scalar reads such as payload ->> generation are compact headers,
        # not a transfer of the full source blob.
        payload_reads=[sql for sql in statements if re.search(
            r'catalogue_(?:metadata_snapshots|contributor_evidence)\.payload\s*(?:AS\s+\w+\s*)?(?:,|FROM\b|$)',sql,re.I)]
        self.assertFalse(payload_reads,'\n'.join(payload_reads))

    async def test_person_read_checks_both_roles_with_one_shared_evidence_job(self):
        entity=await self.person()
        self.app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        await self.person_cache(entity)
        key,config=movie_job('person',777)
        async with self.Session() as db:
            db.add(ContributorEvidence(kind=key[0],native_id=key[1],variant=key[2],config=config,
                expires_at=now()+timedelta(days=1),payload={'domain_availability':{
                    'actor':{'movie':'available','series':'empty'}}}))
            await db.commit()
        initial=(await self.read(entity,'person')).json()
        self.assertTrue(initial['pending'])
        self.assertEqual(initial['roles']['staff'],{'movie':'unknown','series':'unknown','game':'empty'})
        self.key_mock.return_value='fixture'
        profile={'id':777,'combined_credits':{'cast':[{'id':1,'title':'Film','media_type':'movie'}],'crew':[]}}
        with patch('core.tmdb.get_person',AsyncMock(return_value=profile)) as provider:
            await evidence.run_batch(self.Session)
            provider.assert_awaited_once()
        result=(await self.read(entity,'person')).json()
        self.assertEqual(result['roles'],{
            'actor':{'movie':'available','series':'empty','game':'empty'},
            'staff':{'movie':'empty','series':'empty','game':'empty'}})
        self.assertFalse(result['pending'])
        async with self.Session() as db:
            self.assertEqual(await saved_person_tabs(db,entity,include_games=True),result['roles'])
            job=await db.scalar(select(ContributorEvidence))
            job.expires_at=now()-timedelta(seconds=1)
            await db.commit()
        expired=(await self.read(entity,'person')).json()
        self.assertEqual(expired['roles']['staff']['series'],'unknown')
        async with self.Session() as db:
            self.assertEqual((await saved_person_tabs(db,entity,include_games=True))['staff']['series'],'empty')
        profile['combined_credits']['crew']=[{'id':2,'name':'Series','media_type':'tv','job':'Director'}]
        with patch('core.tmdb.get_person',AsyncMock(return_value=profile)):
            await evidence.run_batch(self.Session)
        refreshed=(await self.read(entity,'person')).json()
        self.assertEqual(refreshed['roles']['staff']['series'],'available')
        async with self.Session() as db:
            self.assertEqual((await saved_person_tabs(db,entity,include_games=True))['staff']['series'],'available')
        self.viewer.games_access=False
        screen=(await self.read(entity,'person')).json()
        self.assertEqual(screen['roles']['staff'],{'movie':'empty','series':'available','game':'unknown'})

    async def test_unmapped_or_partial_games_never_disable_and_legacy_cache_reprojects_in_background(self):
        entity=await self.person(tmdb=False);await self.person_cache(entity,unmapped=1)
        self.assertEqual((await self.read(entity)).json()['domains']['game'],'unknown')
        async with self.Session() as db:
            component=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind==COMPONENT))
            component.coverage={**component.coverage,'role_coverage':{'actor':{'source':1,'unmapped':0}}}
            await db.commit()
        # Identity coverage alone does not prove all game/parent metadata is
        # resolved when a positive source connection has no eligible works.
        self.assertEqual((await self.read(entity)).json()['domains']['game'],'unknown')
        async with self.Session() as db:
            component=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind==COMPONENT))
            component.coverage={key:value for key,value in component.coverage.items() if key not in ('credit_policy_version','role_coverage')};await db.commit()
        result=(await self.read(entity)).json()
        self.assertEqual(result['domains']['game'],'unknown');self.assertTrue(result['pending'])
        async with self.Session() as db:
            job=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind==JOB))
            self.assertTrue(job.payload['projection_only'])

    async def test_missing_tmdb_link_is_checked_while_imdb_credits_are_in_backoff(self):
        from core.game_person_identity import JOB as IDENTITY_JOB, GamePersonIdentity
        from models.game_mapping import GameMappingGeneration, GameMappingReference
        entity=await self.person(tmdb=False)
        self.app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        async with self.Session() as db:
            conn=await db.connection()
            await conn.run_sync(GameMappingGeneration.__table__.create,checkfirst=True)
            await conn.run_sync(GameMappingReference.__table__.create,checkfirst=True)
            db.add(MetadataSnapshot(provider='imdb',kind=JOB,external_id='nm777',entity_id=entity,
                next_attempt_at=now()+timedelta(minutes=15),error_code='forbidden'))
            game=CatalogueEntity(kind='game',name='Mapped snapshot game',attributes={'game_class':'game'})
            db.add_all([game, GameMappingGeneration(id='local-imdb',source='imdb',active=True,
                observed_at=now(),coverage={'principal_credits':True})])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=game.id,namespace='igdb.game',external_id='99',source='igdb'),
                CatalogueIdentity(entity_id=game.id,namespace='imdb.title',external_id='tt99',source='reviewed',
                    evidence={'title_type':'videoGame','igdb_id':'99'}),
                GameMappingReference(generation='local-imdb',native='nm777',title='Availability person',
                    data={'value':{'game_ids':['tt99','tt98']}}),
                GameMappingReference(generation='local-imdb',native='tt99',title='Mapped snapshot game',
                    data={'value':{'principals':[{'name':{'id':'nm777'},'category':{'id':'writer'}},
                        {'name':{'id':'nm778'},'category':{'id':'actor'}}]}}),
                GameMappingReference(generation='local-imdb',native='tt98',title='Unmapped game',
                    data={'value':{'principals':[{'name':{'id':'nm777'},'category':{'id':'actor'}}]}}),
            ])
            await db.commit()
        response=await self.read(entity,'person')
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()['pending'])
        self.assertLess(response.json()['retry_after'],60)
        self.assertEqual(response.json()['roles']['actor']['game'],'unavailable')
        self.assertEqual(response.json()['roles']['staff']['game'],'available')
        self.assertEqual(response.json()['roles']['actor']['movie'],'unavailable')
        self.assertEqual(response.json()['roles']['staff']['series'],'unavailable')
        async with self.Session() as db:
            jobs={job.kind:job for job in await db.scalars(select(MetadataSnapshot))}
            self.assertEqual(jobs[JOB].error_code,'forbidden')
            self.assertEqual(jobs[IDENTITY_JOB].entity_id,entity)
            self.assertLess(jobs[IDENTITY_JOB].next_attempt_at,jobs[JOB].next_attempt_at)
        profile={'id':777,'name':'Availability person','imdb_id':'nm777'}
        with patch('core.settings_store.get_server_tmdb_key',return_value='fixture'), \
             patch('core.tmdb.find_by_external_id',AsyncMock(return_value={'person_results':[{'id':777}]})), \
             patch('core.tmdb.get_person_profile',AsyncMock(return_value=profile)):
            self.assertEqual(await GamePersonIdentity(self.Session).run('nm777'),'verified')
        async with self.Session() as db:
            identity=await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace=='tmdb.person'))
            self.assertEqual(identity.entity_id,entity)
            self.assertEqual(identity.external_id,'777')

    async def test_provider_negative_preserves_other_stored_works_and_dlc_does_not_enable_games(self):
        entity=await self.person();await self.person_cache(entity)
        key,config=movie_job('actor',777)
        async with self.Session() as db:
            db.add(ContributorEvidence(kind=key[0],native_id=key[1],variant=key[2],config=config,
                expires_at=now()+timedelta(days=1),payload={'domain_availability':{'actor':{'movie':'empty','series':'empty'}}}))
            movie=CatalogueEntity(kind='movie',name='Other provider movie')
            dlc=CatalogueEntity(kind='game',name='Ordinary DLC',attributes={'game_class':'dlc'})
            db.add_all([movie,dlc]);await db.flush()
            for work in (movie,dlc):db.add(CatalogueCredit(work_id=work.id,contributor_id=entity,provider='wikidata',source_key=str(work.id),role='actor'))
            await db.commit()
        self.assertEqual((await self.read(entity)).json()['domains'],{'movie':'available','series':'empty','game':'empty'})
        async with self.Session() as db:
            job=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind==JOB))
            job.expires_at=now()-timedelta(seconds=1);await db.commit()
        result=(await self.read(entity)).json()
        self.assertEqual(result['domains']['game'],'unknown');self.assertTrue(result['pending'])

    async def test_missing_identities_remain_unknown_and_revoked_viewers_cannot_read_shared_evidence(self):
        entity=await self.person(tmdb=False,imdb=False)
        response=await self.read(entity)
        self.assertEqual(response.json()['domains'],dict.fromkeys(('movie','series','game'),'unknown'))
        self.assertFalse(response.json()['pending'])
        self.viewer.games_access=False
        denied=await self.read(entity);self.assertEqual(denied.status_code,403)
        self.assertNotIn('domains',denied.text)
        self.viewer=None
        denied=await self.read(entity);self.assertEqual(denied.status_code,401)
        self.assertNotIn('domains',denied.text)

    async def test_person_background_worker_populates_shared_summaries_once_and_failures_keep_cooldown(self):
        entity=await self.person(imdb=False)
        self.assertTrue((await self.read(entity)).json()['pending'])
        self.key_mock.return_value='fixture'
        profile={'id':777,'combined_credits':{'cast':[{'id':1,'title':'Film','media_type':'movie'}],'crew':[]}}
        with patch('core.tmdb.get_person',AsyncMock(return_value=profile)) as provider:
            await evidence.run_batch(self.Session)
            result=(await self.read(entity)).json()
            self.assertEqual(result['domains'],{'movie':'available','series':'empty','game':'unknown'})
            self.assertFalse(result['pending'])
            self.assertEqual((await self.read(entity,'staff')).json()['domains']['movie'],'empty')
            await evidence.run_batch(self.Session)
            provider.assert_awaited_once()
        async with self.Session() as db:
            job=await db.scalar(select(ContributorEvidence));job.payload=None;job.attempts=5
            job.expires_at=now()+timedelta(hours=6);await db.commit()
        result=(await self.read(entity)).json()
        self.assertEqual(result['domains']['movie'],'unknown');self.assertFalse(result['pending'])
        async with self.Session() as db:
            self.assertIsNone((await db.scalar(select(ContributorEvidence))).next_attempt_at)

    async def test_company_background_verification_is_distinct_from_search_sampling(self):
        self.app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        async with self.Session() as db:
            company=CatalogueEntity(kind='organization',name='Verified company');db.add(company);await db.flush()
            db.add(CatalogueIdentity(entity_id=company.id,namespace='tmdb.company',external_id='888',source='tmdb'))
            await db.commit();entity=company.id
        self.assertTrue((await self.read(entity,'studio')).json()['pending'])
        self.key_mock.return_value='fixture'
        with patch('core.tmdb.discover_movies',AsyncMock(return_value={'results':[],'total_results':0})), \
             patch('core.tmdb.discover_shows',AsyncMock(return_value={'results':[],'total_results':0})):
            await evidence.run_batch(self.Session)
        result=(await self.read(entity,'studio')).json()
        self.assertEqual(result['domains'],{'movie':'empty','series':'empty','game':'unavailable'})
        self.assertFalse(result['pending'])
        self.viewer.games_access=False
        screen=await self.read(entity,'studio')
        self.assertEqual(screen.status_code,200,screen.text)
        self.assertEqual(screen.json()['domains'],{**result['domains'],'game':'unknown'})
        async with self.Session() as db:
            snapshot=await saved_studio_tabs(db,f'catalogue:{entity}',include_games=False)
            self.assertEqual(snapshot,screen.json()['domains'])

        with patch('core.tmdb.get_company',AsyncMock(return_value={'id':888,'name':'Verified company'})):
            response=await self.client.get(f'/tracking/contributors/studio/catalogue:{entity}?include_tab_snapshot=true&source=local')
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['tab_domains'],snapshot)
        self.viewer=None
        guest=await self.read(entity,'studio')
        self.assertEqual(guest.json()['domains'],snapshot)
        with patch('core.tracking_access.get_global_settings',AsyncMock(return_value=None)):
            denied=await self.read(entity,'studio')
        self.assertEqual(denied.status_code,401)

    async def test_unlinked_company_uses_local_screen_credits_on_first_render(self):
        self.app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        async with self.Session() as db:
            company=CatalogueEntity(kind='organization',name='Games studio')
            game=CatalogueEntity(kind='game',name='Stored game',attributes={'game_class':'game'})
            db.add_all([company,game]);await db.flush()
            db.add(CatalogueCredit(work_id=game.id,contributor_id=company.id,provider='igdb',source_key='game',
                role='developer'))
            await db.commit()
        path=f'/tracking/contributors/studio/catalogue:{company.id}'
        states={'movie':'unavailable','series':'unavailable','game':'available'}
        for media in ('all','game'):
            response=await self.client.get(f'{path}?media_type={media}&include_tab_snapshot=true')
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['tab_domains'],states)
        self.assertEqual((await self.client.get(f'{path}/availability')).json()['domains'],states)

        async with self.Session() as db:
            film=CatalogueEntity(kind='movie',name='Stored movie')
            db.add(film);await db.flush()
            db.add(CatalogueCredit(work_id=film.id,contributor_id=company.id,provider='wikidata',source_key='movie',
                role='producer'))
            await db.commit()
        response=await self.client.get(f'{path}?media_type=game&include_tab_snapshot=true')
        self.assertEqual(response.json()['tab_domains'],{**states,'movie':'available'})

    async def test_tmdb_only_person_uses_local_games_when_imdb_is_unlinked(self):
        self.app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        entity=await self.person(imdb=False)
        path=f'/tracking/contributors/person/catalogue:{entity}'
        profile={'id':777,'name':'Availability person','combined_credits':{'cast':[],'crew':[]}}
        with patch('core.tmdb.get_person',AsyncMock(return_value=profile)):
            response=await self.client.get(f'{path}?include_tab_snapshot=true')
            self.assertEqual(response.json()['tab_roles']['actor']['game'],'unavailable')
            self.assertEqual((await self.client.get(f'{path}/availability')).json()['roles']['actor']['game'],'unavailable')
            async with self.Session() as db:
                game=CatalogueEntity(kind='game',name='Stored game',attributes={'game_class':'game'})
                db.add(game);await db.flush()
                db.add(CatalogueCredit(work_id=game.id,contributor_id=entity,provider='igdb',source_key='cast',
                    role='actor'))
                await db.commit()
            response=await self.client.get(f'{path}?include_tab_snapshot=true')
            self.assertEqual(response.json()['tab_roles']['actor']['game'],'available')


    async def test_first_game_page_uses_full_screen_roles_and_archive_is_acting(self):
        from sqlalchemy import text
        self.app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        entity=await self.person()
        async with self.Session.begin() as db:
            movie=CatalogueEntity(kind='movie',name='Small part')
            series=CatalogueEntity(kind='series',name='Crew')
            game=CatalogueEntity(kind='game',name='Stored',attributes={'game_class':'game'})
            db.add_all([movie,series,game])
            await db.flush()
            db.add_all([CatalogueCredit(work_id=w.id,contributor_id=entity,provider='imdb',source_key=role,
                role=role,attributes={'principal':False}) for w,role in
                [(movie,'actor'),(series,'producer'),(game,'archive_footage')]])
        path=f'/tracking/contributors/person/catalogue:{entity}'
        page=(await self.client.get(path,params={'media_type':'game','include_tab_snapshot':True})).json()
        self.assertEqual(page['tab_roles']['actor'],dict(movie='available',series='unknown',game='available'))
        self.assertEqual(page['tab_roles']['staff'],dict(movie='unknown',series='available',game='unknown'))
        self.assertFalse(page.get('tab_availability_current'))
        async with self.Session.begin() as db:
            await db.execute(text('DELETE FROM contributor_tab_index WHERE entity_id=:id'),{'id':entity})
            await db.execute(text('SELECT backfill_contributor_tabs(0,10000)'))
            await db.execute(text('SELECT backfill_contributor_tabs(0,10000)'))
            self.assertEqual(tuple((await db.execute(text('SELECT movie,staff_series FROM contributor_tab_index WHERE entity_id=:id'),
                {'id':entity})).one()),(True,True))
            (await db.get(CatalogueEntity,movie.id)).attributes={'adult':True}
            await db.flush()
            self.assertFalse(await db.scalar(text('SELECT movie FROM contributor_tab_index WHERE entity_id=:id'),{'id':entity}))

    async def test_first_screen_response_includes_new_provider_works_and_tabs(self):
        self.app.dependency_overrides[get_optional_user_or_api_key]=lambda:self.viewer
        entity=await self.person(imdb=False)
        self.key_mock.return_value='fixture'
        profile={'id':777,'name':'Availability person','combined_credits':{'cast':[
            {'id':121,'media_type':'movie','title':'Acting'}],'crew':[
            {'id':122,'media_type':'tv','name':'Staff','job':'Writer'}]}}
        path=f'/tracking/contributors/person/catalogue:{entity}?include_tab_snapshot=true'
        with patch('core.tmdb.get_person',AsyncMock(return_value=profile)) as fetch:
            first=(await self.client.get(path)).json()
            warm=(await self.client.get(path)).json()
            fetch.assert_awaited_once()
        self.assertEqual(first['tab_roles'],warm['tab_roles'])
        self.assertEqual(first['tab_roles']['staff']['series'],'available')
        self.assertEqual(first['tab_roles']['staff']['movie'],'empty')
        self.assertTrue(first['tab_availability_current'])
        self.assertEqual(first['total'],1)
        self.assertEqual(first['total'],warm['total'])
