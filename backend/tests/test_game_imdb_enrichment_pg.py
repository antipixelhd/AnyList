"""Durable full/partial IMDb ingestion and existing-game/person boundaries."""
import asyncio
import gzip
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import event, func, select

import test_catalogue_pg as fixture
from core import catalogue
from core.catalogue_providers import ProviderError
from core.game_imdb_enrichment import GameIMDbEnrichment, request, status, snapshot, now, JOB, COMPONENT, PAGE
from models import User, Media
from models.base import MediaType
from models.catalogue import (CatalogueCredit, CatalogueEntity, CatalogueIdentity, MetadataSnapshot,
                              CharacterAppearance, CharacterPerformance, CatalogueRelationship)
from models.games import GameEntry


def actor(native):
    return {'name':{'id':native,'nameText':{'text':'Exact namesake'}},'category':{'id':'actor','text':'Cast'},
            'characters':[{'name':'Hero'}],'attributes':[{'text':'voice'}]}


def page(rows,total,more=False,cursor=None):
    return {'header':{'id':'tt123','titleText':{'text':'IMDb name must not replace IGDB'},
        'titleType':{'id':'videoGame'}},'rows':rows,'total':total,'has_next':more,'cursor':cursor}


@unittest.skipUnless(fixture.URL,'Requires explicit disposable catalogue PostgreSQL')
class IMDbEnrichmentTests(unittest.IsolatedAsyncioTestCase):
    async def publish_dataset(self, rows, title='Local title', native='tt123'):
        from core import game_mapping_index as index
        generation = await index.begin(self.Session, 'imdb')
        data = dict(id=native, title=title, principals=rows)
        await index.write(self.Session, generation, [dict(**data, data=data, imdb_ids=[native])])
        await index.publish(self.Session, generation, {'complete': True, 'principal_credits': True, 'principal_digest': True, 'rows': 1})
        return generation

    async def test_principal_queue_only_updates_changed_cast(self):
        from core import game_principal_queue as queue
        from core.game_imdb_snapshot import DATASET

        async def active():
            async with self.Session() as db:
                return list(await db.scalars(select(CatalogueCredit.source_key).where(
                    CatalogueCredit.provider == DATASET,
                    CatalogueCredit.attributes['source_active'].as_boolean().is_distinct_from(False))))

        await self.publish_dataset([actor('nm1')])
        self.assertEqual(await queue.drain(self.service), 1)
        first = await active()
        self.assertEqual(len(first), 1)
        await self.publish_dataset([actor('nm1')], 'Renamed')
        statements = []
        def record(conn, cursor, statement, *args):
            statements.append(statement)
        event.listen(self.engine.sync_engine, 'before_cursor_execute', record)
        try:
            self.assertEqual(await queue.drain(self.service), 0)
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', record)
        self.assertEqual(len(statements), 1)
        self.assertNotIn('catalogue_identities', statements[0])
        self.assertEqual(await queue.recover(self.Session), 0)
        await self.publish_dataset([actor('nm2')], 'Renamed')
        self.assertEqual(await queue.drain(self.service), 1)
        self.assertNotEqual(first, await active())
        await self.publish_dataset([], 'Renamed')
        self.assertEqual(await queue.drain(self.service), 1)
        self.assertEqual(await active(), [])
        self.source.credits.assert_not_awaited()

    async def test_principal_queue_recovers_lease_and_remap(self):
        from core import game_principal_queue as queue
        await self.publish_dataset([actor('nm1')], native='tt456')
        async with self.Session.begin() as db:
            binding = await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace=='imdb.title'))
            binding.external_id = 'tt456'
            job = await db.scalar(snapshot(JOB, self.work_id))
            job.lease_until = now() + timedelta(minutes=2)
            job.lease_token = 'foreground'
        self.assertEqual(await queue.recover(self.Session), 1)
        self.assertEqual(await queue.recover(self.Session), 0)
        self.assertEqual(await queue.drain(self.service), 0)
        async with self.Session.begin() as db:
            job = await db.scalar(snapshot(JOB, self.work_id))
            self.assertEqual(job.lease_token, 'foreground')
            job.lease_token = job.lease_until = None
            await queue.enqueue(db, [self.work_id, self.work_id])
        self.assertEqual(await queue.drain(self.service), 1)
        async with self.Session() as db:
            job = await db.scalar(snapshot(JOB, self.work_id))
            self.assertEqual(job.coverage['principal_title'], 'tt456')
        self.assertEqual(await queue.drain(self.service), 0)

    async def test_dataset_import_recovers_forbidden_game_credits_and_prefers_live_credits(self):
        from core.game_imdb_snapshot import people_samples, title_reference, title_with_fallback
        from core.game_imdb_source import IMDbGameSource
        from core.game_mapping_import import imdb_subset, import_jsonl
        from core.game_people_discovery import GamePeopleDiscovery
        from core.media_details import work_details
        from models.game_mapping import GameMappingGeneration

        def actor_card(name, details):
            return next(row for row in details['people'] if row['name'] == name)

        with TemporaryDirectory() as directory:
            folder = Path(directory)
            feeds = {
                'basics': 'tconst\ttitleType\tprimaryTitle\toriginalTitle\tstartYear\n'
                    'tt123\tvideoGame\tLocal title\tLocal title\t2020\n'
                    'tt124\tmovie\tExcluded movie\tExcluded movie\t2020\n',
                'akas': 'titleId\ttitle\ttypes\tattributes\tisOriginalTitle\n',
                'principals': 'tconst\tordering\tnconst\tcategory\tjob\tcharacters\n'
                    'tt123\t1\tnm1\tactor\t\\N\t["Local hero"]\n'
                    'tt123\t2\tnm1\tactor\t\\N\t["Local hero"]\n'
                    'tt123\t3\tnm3\tactress\t\\N\t["Ally"]\n'
                    'tt124\t1\tnm8\tactor\t\\N\t\\N\n',
                'names': 'nconst\tprimaryName\nnm1\tExact namesake\nnm3\tBackup actor\nnm8\tScreen only\n',
            }
            paths = {}
            for name, content in feeds.items():
                path = folder / (name + '.tsv.gz')
                with gzip.open(path, 'wt', encoding='utf-8') as target:
                    target.write(content)
                paths[name] = path
            export = folder / 'games.jsonl'
            self.assertEqual(imdb_subset(export, include_credits=True, **paths), 3)
            await import_jsonl(self.Session, 'imdb', export)

        source = IMDbGameSource()
        source.people_candidates = AsyncMock(return_value=[
            {'id': 'nm1', 'name': 'Exact namesake'}, {'id': 'nm8', 'name': 'Exact namesake'}])
        with patch('core.game_people_presence.presence', new=AsyncMock(side_effect=ProviderError('forbidden'))):
            result = await GamePeopleDiscovery(self.Session, source=source).search('Exact namesake')
        self.assertTrue(result['partial'])
        self.assertFalse(result['unavailable'])
        self.assertFalse(result['pending'])
        self.assertEqual(list(result['samples']), ['nm1'])
        self.assertFalse(result['samples']['nm1']['complete'])
        self.assertEqual(len(result['samples']['nm1']['rows']), 1)

        forbidden = ProviderError('forbidden')
        header = await title_with_fallback(self.Session, AsyncMock(side_effect=forbidden), 'tt123')
        self.assertEqual(header['titleText']['text'], 'Local title')
        self.source.credits.side_effect = forbidden
        self.assertEqual(await self.service.run(self.work_id), 'retry')
        for _ in range(3):
            async with self.Session() as db:
                job = await db.scalar(snapshot(JOB, self.work_id))
                self.assertEqual(job.attempts, 1)
                state = await request(db, self.work_id)
                self.assertEqual((state['state'], state['pending'], state['complete'], state['error']),
                    ('ready', False, False, None))
                self.assertIsNone(job.next_attempt_at)
                self.assertIsNone(job.expires_at)
                await db.commit()
            self.assertEqual(await self.service.run(self.work_id), 'cached')
        self.source.credits.assert_awaited_once()
        async with self.Session() as db:
            details = await work_details(db, await db.get(CatalogueEntity, self.work_id), extras=False)
        self.assertEqual(actor_card('Exact namesake', details)['characters'], ['Local hero'])
        self.assertEqual(actor_card('Backup actor', details)['characters'], ['Ally'])

        # A provider denial survives a due timestamp. Only a new access
        # revision can authorize the live credits recovery.
        from core.config import settings
        self.source.credits.side_effect = None
        with patch.object(settings,'imdb_title_credit_access_revision',settings.imdb_title_credit_access_revision+1):
            async with self.Session.begin() as db:
                self.assertTrue((await request(db,self.work_id))['pending'])
            self.assertEqual(await self.service.run(self.work_id), 'ready')
        async with self.Session() as db:
            details = await work_details(db, await db.get(CatalogueEntity, self.work_id), extras=False)
            remote = actor_card('Exact namesake', details)
            self.assertEqual(remote['characters'], ['Hero'])
            self.assertEqual([row['source'] for row in remote['credit_performances']], ['imdb'])
            self.assertEqual(actor_card('Backup actor', details)['characters'], ['Ally'])
            generation = await db.scalar(select(GameMappingGeneration).where(GameMappingGeneration.active.is_(True)))
            generation.observed_at = now() - timedelta(days=3)
            await db.commit()
        self.assertIsNone(await title_reference(self.Session, 'tt123'))
        self.assertEqual(await people_samples(self.Session, 'Exact namesake'), ({}, False))

    async def test_qualified_release_week_credits_refresh_daily_then_return_to_weekly(self):
        from core.game_background import RELEASE_SOURCE
        from models.game_runner import GameMapperInterest
        stamp=now()
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.work_id)
            work.attributes={**work.attributes,'release_date':stamp.date().isoformat()}
            db.add(GameMapperInterest(source=RELEASE_SOURCE+stamp.date().isoformat(),game='10',category=3,
                expires_at=stamp+timedelta(days=6)))
            await db.commit()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        async with self.Session() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            self.assertAlmostEqual((job.expires_at-job.fetched_at).total_seconds(),86400,delta=1)
            interest=await db.scalar(select(GameMapperInterest))
            interest.expires_at=now()-timedelta(seconds=1)
            work=await db.get(CatalogueEntity,self.work_id)
            work.attributes={**work.attributes,'release_date':'2020-12-31'}
            await db.commit()
        await self.due()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        async with self.Session() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            self.assertAlmostEqual((job.expires_at-job.fetched_at).total_seconds(),7*86400,delta=1)
        self.assertEqual(len(await self.active()),2)

    async def test_adaptive_pages_resume_promote_expire_and_preserve_refresh_identities(self):
        from core.game_work import demand,job_key,work_context,Priority
        from models.game_runner import GameWorkDemand
        rows=[actor(f'nm{i+1}') for i in range(501)];rows[100]=rows[0]
        calls=[]
        async def credits(native,cursor,*,page_size=100):
            offset=int(cursor or 0);end=min(len(rows),offset+page_size);calls.append(page_size)
            return page(rows[offset:end],len(rows),end<len(rows),str(end) if end<len(rows) else None)
        self.source.credits=credits;self.service.page_budget=1
        async def promote():
            async with self.Session() as db:
                with work_context(Priority.DIRECT):await demand(db,job_key('imdb',JOB,self.work_id))
                await db.commit()
        await promote()
        self.assertEqual(await self.service.run(self.work_id),'partial');self.assertEqual(calls,[100])
        async with self.Session() as db:
            record=await db.get(GameWorkDemand,job_key('imdb',JOB,self.work_id))
            record.active_until=now()-timedelta(seconds=1);await db.commit()
        self.assertEqual(await self.service.run(self.work_id),'partial');self.assertEqual(calls,[100,100])
        await promote()
        self.service=GameIMDbEnrichment(self.Session,bindings=self.bindings,page_budget=1)
        self.assertEqual(await self.service.run(self.work_id),'partial')
        async with self.Session() as db:
            record=await db.get(GameWorkDemand,job_key('imdb',JOB,self.work_id))
            record.active_until=now()-timedelta(seconds=1);await db.commit()
        self.service=GameIMDbEnrichment(self.Session,bindings=self.bindings,page_budget=1)
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertEqual(calls,[100,100,250,100])
        original=[(r.id,r.source_key,r.position) for r in await self.active()]
        self.assertEqual(len(original),501);self.assertEqual(len({r[1] for r in original}),501)
        await self.due();await promote();calls.clear()
        self.assertEqual(await self.service.run(self.work_id),'partial')
        self.assertEqual(calls,[250],'A usable complete projection permits a larger first refresh page')
        self.assertEqual([(r.id,r.source_key,r.position) for r in await self.active()],original)
        for _ in range(4):
            result=await self.service.run(self.work_id)
            if result=='ready':break
            self.assertEqual(result,'partial')
        self.assertEqual(result,'ready')
        self.assertEqual([(r.id,r.source_key,r.position) for r in await self.active()],original)

    async def test_background_and_size_fallback_keep_small_pages(self):
        from core.game_work import demand,job_key,work_context,Priority
        state={'title_id':'tt123','cursor':'old-100-cursor'}
        self.assertEqual(await self.service.page_size(self.work_id,state),100)
        async with self.Session() as db:
            with work_context(Priority.DIRECT):await demand(db,job_key('imdb',JOB,self.work_id))
            await db.commit()
        self.assertEqual(await self.service.page_size(self.work_id,state),250)
        self.assertEqual(await self.service.page_size(self.work_id,{**state,'page_size_fallback':True}),100)
        calls=[];rows=[actor('nm1')]*401
        async def credits(native,cursor,*,page_size=100):
            calls.append(page_size);offset=int(cursor or 0);end=min(offset+100,len(rows))
            result=page(rows[offset:end],len(rows),end<len(rows),str(end) if end<len(rows) else None)
            if page_size>100:result['page_size_fallback']=True
            return result
        self.source.credits=credits;self.service.page_budget=1
        for _ in range(6):
            result=await self.service.run(self.work_id)
            if result=='ready':break
            self.assertEqual(result,'partial')
        self.assertEqual(result,'ready');self.assertEqual(calls,[100,250,100,100,100])
        self.assertEqual(len(await self.active()),401)

    async def test_changed_dependency_wakes_parked_stale_binding_without_restarting_active_retry(self):
        from core.game_mapping_lifecycle import invalidate
        async with self.Session() as db:
            binding=await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace=='imdb.title'))
            binding.source='matched';binding.evidence={**binding.evidence,'mapping_state':'stale','dependencies':['igdb:10']}
            job=await db.scalar(snapshot(JOB,self.work_id))
            job.coverage={'state':'unresolved','retry_mode':'on_demand'}
            job.next_attempt_at=None;job.expires_at=now()+timedelta(days=90);await db.commit()
            await invalidate(db,['igdb:other']);await db.commit()
            await db.refresh(job);self.assertIsNone(job.next_attempt_at)
            await invalidate(db,['igdb:10']);await db.commit()
            await db.refresh(job);self.assertIsNotNone(job.next_attempt_at);self.assertIsNone(job.expires_at)
            marker=job.coverage['mapping_revalidation']
            await invalidate(db,['igdb:10']);await db.commit();await db.refresh(job)
            self.assertEqual(job.coverage['mapping_revalidation'],marker)

    async def test_dlc_credits_publish_against_verified_participation_parent(self):
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.work_id)
            work.attributes={**work.attributes,'game_class':'dlc'}
            parent=CatalogueEntity(kind='game',name='Parent',attributes={'game_class':'game','igdb_id':'11'})
            db.add(parent);await db.flush()
            db.add(CatalogueRelationship(source_id=work.id,target_id=parent.id,relation='dlc',provider='igdb',attributes={}))
            await db.commit()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertEqual(len(await self.active()),2)
        async with self.Session() as db:
            self.assertIsNone((await db.scalar(snapshot(JOB,self.work_id))).error_code)
            self.assertEqual((await db.scalar(select(GameEntry))).notes,'Private draft')

    async def test_settled_unmatched_job_clears_old_error_and_uses_age_based_demand(self):
        async with self.Session() as db:
            work = await db.get(CatalogueEntity, self.work_id)
            work.created_at = now() - timedelta(days=90)
            job=await db.scalar(snapshot(JOB,self.work_id))
            job.error_code='rate_limited';job.attempts=9
            job.coverage={'mapping_revalidation':'current'};await db.commit()
        self.bindings.resolve.return_value={'status':'unresolved'}
        self.assertEqual(await self.service.run(self.work_id),'unresolved')
        self.source.credits.assert_not_awaited()
        async with self.Session() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            self.assertIsNone(job.error_code);self.assertIsNone(job.next_attempt_at)
            self.assertEqual(job.attempts,0)
            self.assertGreater(job.expires_at,now()+timedelta(days=89))

    async def test_newly_discovered_old_game_gets_an_early_demand_only_recheck(self):
        self.bindings.resolve.return_value = {'status': 'unmapped'}
        self.assertEqual(await self.service.run(self.work_id), 'unmapped')
        async with self.Session() as db:
            job = await db.scalar(snapshot(JOB, self.work_id))
            self.assertIsNotNone(job.fetched_at)
            self.assertIsNone(job.next_attempt_at)
            self.assertLessEqual(job.expires_at, now() + timedelta(days=1))
            self.assertFalse((await request(db, self.work_id))['pending'])

    async def test_explicit_title_credit_denial_is_shared_and_recheck_requires_access_revision(self):
        from core.config import settings
        from core.game_imdb_enrichment import ACCESS

        self.source.credits.side_effect = ProviderError('not_entitled')
        self.assertEqual(await self.service.run(self.work_id), 'retry')
        async with self.Session.begin() as db:
            other = CatalogueEntity(kind='game', name='Another game',attributes={'game_class':'game','igdb_id':'11'})
            db.add(other)
            await db.flush()
            other_id = other.id
            db.add_all([CatalogueIdentity(entity_id=other_id,namespace='igdb.game',external_id='11',source='igdb'),
                CatalogueIdentity(entity_id=other_id,namespace='imdb.title',external_id='tt124',source='reviewed',
                    evidence={'title_type':'videoGame','igdb_id':'11'})])
            await db.flush()
            await request(db, other_id)
            self.assertIsNotNone(await db.scalar(snapshot(ACCESS, 'web-title-credits:v1')))
        self.assertEqual(await self.service.run(other_id), 'retry')
        self.source.credits.assert_awaited_once()
        async with self.Session.begin() as db:
            self.assertFalse((await request(db, self.work_id))['pending'])
            with patch.object(settings, 'imdb_title_credit_access_revision', 2):
                self.assertTrue((await request(db, self.work_id))['pending'])

    async def test_expired_raw_credit_denial_stays_parked_but_mapping_denial_retries(self):
        from core.config import settings
        from core.game_imdb_enrichment import ACCESS

        self.bindings.resolve.side_effect = ProviderError('forbidden')
        self.assertEqual(await self.service.run(self.work_id), 'retry')
        async with self.Session() as db:
            job = await db.scalar(snapshot(JOB, self.work_id))
            self.assertIsNotNone(job.next_attempt_at)
            self.assertNotIn('access_revision', job.coverage)
        self.source.credits.assert_not_awaited()

        self.bindings.resolve.side_effect = None
        self.source.credits.side_effect = ProviderError('forbidden')
        await self.due()
        self.assertEqual(await self.service.run(self.work_id), 'retry')
        async with self.Session.begin() as db:
            job = await db.scalar(snapshot(JOB, self.work_id))
            self.assertIsNone(job.expires_at)
            self.assertIsNone(job.next_attempt_at)
            access = await db.scalar(snapshot(ACCESS, 'web-title-credits:v1'))
            self.assertIsNotNone(access)
            self.assertEqual(access.error_code, 'forbidden')
        from core.game_background import GameBackground
        background = GameBackground(self.Session)
        try:
            deadline = await background.canonical_job('imdb', JOB, self.work_id, self.work_id, self.service)
            self.assertGreater(deadline, now() + timedelta(hours=23))
        finally:
            await background.close()
        async with self.Session.begin() as db:
            job = await db.scalar(snapshot(JOB, self.work_id))
            job.expires_at = now() - timedelta(days=1)
        async with self.Session.begin() as db:
            self.assertFalse((await request(db, self.work_id))['pending'])
        self.assertEqual(await self.service.run(self.work_id), 'cached')
        self.source.credits.assert_awaited_once()
        async with self.Session.begin() as db:
            with patch.object(settings, 'imdb_title_credit_access_revision', 2):
                self.assertTrue((await request(db, self.work_id))['pending'])

    async def test_repeated_identity_failure_waits_for_demand_and_new_binding_recovers(self):
        self.bindings.resolve.side_effect=ProviderError('identity_conflict')
        for _ in range(3):
            await self.due();self.assertEqual(await self.service.run(self.work_id),'retry')
        async with self.Session() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            self.assertIsNone(job.next_attempt_at);self.assertGreater(job.expires_at,now()+timedelta(days=89))
            self.assertFalse((await request(db,self.work_id))['pending'])
            from core.game_imdb_enrichment import retry_unmapped
            await retry_unmapped(db,self.work_id);await db.commit()
        self.bindings.resolve.side_effect=None
        self.assertEqual(await self.service.run(self.work_id),'ready')

    async def test_legacy_unbound_retry_cannot_search_or_restart_on_demand(self):
        async with self.Session.begin() as db:
            await db.delete(await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace=='imdb.title')))
        worker=GameIMDbEnrichment(self.Session)
        worker.bindings.reverse_lookup=AsyncMock(side_effect=AssertionError('reverse lookup'))
        worker.bindings.wiki.game_item=AsyncMock(side_effect=AssertionError('IGDB lookup'))
        self.assertEqual(await worker.run(self.work_id),'unmapped')
        async with self.Session.begin() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            job.expires_at=now()-timedelta(days=1)
            self.assertFalse((await request(db,self.work_id))['pending'])
            self.assertIsNone(job.next_attempt_at)
        self.assertEqual(await worker.run(self.work_id),'cached')

    async def test_unmapped_job_without_a_verified_root_keeps_its_cooldown(self):
        async with self.Session() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            job.coverage={'state':'unmapped','complete':False};job.next_attempt_at=None
            job.expires_at=now()+timedelta(days=7);await db.commit()
        async with self.Session() as db:
            self.assertFalse((await request(db,self.work_id))['pending'])
            job=await db.scalar(snapshot(JOB,self.work_id))
            self.assertIsNone(job.next_attempt_at)

    async def test_verified_binding_recovers_cached_unmapped_job_without_provider_work(self):
        async with self.Session() as db:
            binding=await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace=='imdb.title',CatalogueIdentity.entity_id==self.work_id))
            binding.evidence={**binding.evidence,'igdb_id':'10'}
            job=await db.scalar(snapshot(JOB,self.work_id))
            job.coverage={'state':'unmapped','complete':False};job.payload={'state':'unmapped'}
            job.next_attempt_at=None;job.expires_at=now()+timedelta(days=7)
            await db.commit()
        async with self.Session() as db:
            state=await request(db,self.work_id);await db.commit()
        self.assertTrue(state['pending'])
        self.bindings.resolve.assert_not_awaited()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertEqual(len(await self.active()),2)

    async def test_negative_retry_preserves_active_lease_and_completed_job(self):
        from core.game_imdb_enrichment import retry_unmapped
        for coverage,lease in [({'state':'unmapped','complete':False},now()+timedelta(minutes=3)),
                ({'state':'complete','complete':True},None)]:
            async with self.Session() as db:
                job=await db.scalar(snapshot(JOB,self.work_id))
                job.coverage=coverage;job.payload={'keep':True};job.next_attempt_at=None
                job.lease_until=lease;job.expires_at=now()+timedelta(days=7)
                await db.commit()
            async with self.Session() as db:
                await retry_unmapped(db,self.work_id);await db.commit()
            async with self.Session() as db:
                job=await db.scalar(snapshot(JOB,self.work_id))
                self.assertEqual(job.payload,{'keep':True});self.assertIsNone(job.next_attempt_at)

    async def test_supported_v6_binding_accepts_new_title_credit_publication(self):
        from core.game_title_match import decide
        from test_game_title_match import game
        proof={**decide({'id':'tt123','title':'IGDB game','year':2020},
            [game(name='IGDB game',year=2020)],complete=True,branches=[])['evidence'],'version':6}
        async with self.Session() as db:
            binding=await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace=='imdb.title',CatalogueIdentity.external_id=='tt123'))
            binding.source='matched';binding.evidence={'title_type':'videoGame','igdb_id':'10','matcher_version':6,'matching':proof,'mapping_state':'active'}
            await db.commit()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertEqual(len(await self.active()),2)

    async def asyncSetUp(self):
        await fixture.CatalogueDatabaseTests.asyncSetUp(self)
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda conn:GameEntry.__table__.create(conn))
        async with self.Session() as db:
            work=CatalogueEntity(kind='game',name='IGDB game',image_url='https://images.igdb.com/selected.jpg',
                attributes={'game_class':'game','igdb_id':'10','release_date':'2020-01-01'},
                protected_fields=['image_url'])
            user=User(username='player',email='player@example.test',api_key='fixture-player',games_access=True)
            db.add_all([work,user]);await db.flush()
            self.work_id,self.user_id=work.id,user.id
            db.add_all([CatalogueIdentity(entity_id=work.id,namespace='igdb.game',external_id='10',source='igdb'),
                CatalogueIdentity(entity_id=work.id,namespace='imdb.title',external_id='tt123',source='reviewed',
                    evidence={'title_type':'videoGame'})])
            db.add(GameEntry(user_id=user.id,work_id=work.id,status='playing',notes='Private draft',total_seconds=12345))
            await request(db,work.id);await db.commit()
        self.source=SimpleNamespace(credits=AsyncMock(return_value=page([actor('nm1'),actor('nm2')],2)))
        self.bindings=SimpleNamespace(source=self.source,
            resolve=AsyncMock(return_value={'status':'bound','binding':{'id':'tt123'}}))
        self.service=GameIMDbEnrichment(self.Session,bindings=self.bindings)

    asyncTearDown=fixture.CatalogueDatabaseTests.asyncTearDown

    async def active(self):
        async with self.Session() as db:
            return list(await db.scalars(select(CatalogueCredit).where(CatalogueCredit.work_id==self.work_id,
                CatalogueCredit.provider=='imdb',CatalogueCredit.attributes['source_active'].astext=='true')
                .order_by(CatalogueCredit.position)))

    async def due(self):
        async with self.Session() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            job.next_attempt_at=now()-timedelta(seconds=1)
            job.expires_at=now()-timedelta(seconds=1)
            await db.commit()

    async def test_full_ingestion_is_idempotent_and_cached_without_touching_private_state(self):
        self.assertEqual(await self.service.run(self.work_id),'ready')
        first=[row.id for row in await self.active()]
        self.assertEqual(len(first),2)
        self.assertEqual(await self.service.run(self.work_id),'cached')
        self.source.credits.assert_awaited_once()
        await self.due()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertEqual([row.id for row in await self.active()],first)
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.work_id)
            self.assertEqual((work.name,work.image_url),('IGDB game','https://images.igdb.com/selected.jpg'))
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueEntity).where(CatalogueEntity.kind=='game')),1)
            entry=await db.scalar(select(GameEntry).where(GameEntry.user_id==self.user_id))
            self.assertEqual((entry.notes,entry.total_seconds),('Private draft',12345))
            component=await db.scalar(snapshot(COMPONENT,'tt123'))
            self.assertTrue(component.coverage['source_complete'])
            self.assertFalse(component.coverage['credits_complete'])
            self.assertEqual(await db.scalar(select(func.count()).select_from(MetadataSnapshot).where(MetadataSnapshot.kind==PAGE)),1)

    async def test_interrupted_pagination_is_partial_and_resumes_after_the_last_committed_page(self):
        self.source.credits.side_effect=[page([actor('nm1')],2,True,'next'),ProviderError('unavailable')]
        self.assertEqual(await self.service.run(self.work_id),'retry')
        self.assertEqual(len(await self.active()),1)
        async with self.Session() as db:
            self.assertIsNone(await db.scalar(snapshot(COMPONENT,'tt123')))
            state=await status(db,self.work_id)
            self.assertFalse(state['complete']);self.assertTrue(state['pending'])
            job=await db.scalar(snapshot(JOB,self.work_id))
            self.assertEqual(job.payload['cursor'],'next')
        self.source.credits.side_effect=None
        self.source.credits.return_value=page([actor('nm2')],2)
        await self.due()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertEqual(self.source.credits.call_args.args,('tt123','next'))
        self.assertEqual(len(await self.active()),2)

    async def test_partial_refresh_preserves_a_complete_cached_projection_until_publication(self):
        await self.service.run(self.work_id)
        first=[row.id for row in await self.active()]
        async with self.Session() as db:
            original=await db.scalar(snapshot(COMPONENT,'tt123'))
            fetched=original.fetched_at
        await self.due()
        self.source.credits.side_effect=[page([actor('nm3')],2,True,'next'),ProviderError('unavailable')]
        self.assertEqual(await self.service.run(self.work_id),'retry')
        self.assertEqual([row.id for row in await self.active()],first)
        async with self.Session() as db:
            self.assertEqual((await db.scalar(snapshot(COMPONENT,'tt123'))).fetched_at,fetched)
        self.source.credits.side_effect=None
        self.source.credits.return_value=page([actor('nm4')],2)
        await self.due()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertFalse(set(first)&{row.id for row in await self.active()})
        self.assertEqual(len(await self.active()),2)

    async def test_concurrent_requests_share_work_and_do_not_block_a_tracking_write(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def load(*args):
            entered.set();await release.wait()
            return page([actor('nm1')],1)
        self.source.credits.side_effect=load
        first=asyncio.create_task(self.service.run(self.work_id))
        await entered.wait()
        second=asyncio.create_task(self.service.run(self.work_id))
        async with self.Session() as db:
            entry=await db.scalar(select(GameEntry).where(GameEntry.user_id==self.user_id))
            entry.notes='New pending write committed during fetch'
            await db.commit()
        release.set()
        self.assertEqual(await asyncio.gather(first,second),['ready','ready'])
        self.source.credits.assert_awaited_once()
        async with self.Session() as db:
            self.assertEqual((await db.scalar(select(GameEntry))).notes,'New pending write committed during fetch')

    async def test_refresh_preserves_a_reviewed_character_association_on_a_retired_source_credit(self):
        await self.service.run(self.work_id)
        reviewed=(await self.active())[0]
        async with self.Session() as db:
            character=CatalogueEntity(kind='character',name='Reviewed character')
            db.add(character);await db.flush()
            appearance=CharacterAppearance(work_id=self.work_id,character_id=character.id,provider='reviewed')
            db.add(appearance);await db.flush()
            performance=CharacterPerformance(work_id=self.work_id,credit_id=reviewed.id,
                appearance_id=appearance.id,source='reviewed',language='en')
            db.add(performance);await db.commit()
            performance_id=performance.id
        await self.due()
        self.source.credits.return_value=page([actor('nm3')],1)
        self.assertEqual(await self.service.run(self.work_id),'ready')
        active=await self.active()
        self.assertEqual(len(active),2)
        self.assertIn(reviewed.id,{row.id for row in active})
        async with self.Session() as db:
            preserved=await db.get(CharacterPerformance,performance_id)
            self.assertEqual((preserved.credit_id,preserved.source,preserved.language),(reviewed.id,'reviewed','en'))
            # Source completeness describes the new retrieved connection; it
            # must not count or erase independently reviewed catalogue facts.
            component=await db.scalar(snapshot(COMPONENT,'tt123'))
            self.assertEqual(component.payload['received'],1)

    async def test_existing_movie_person_uses_verified_external_id_and_namesakes_stay_distinct(self):
        async with self.Session() as db:
            person=CatalogueEntity(kind='person',name='Movie actor',attributes={})
            db.add(person);await db.flush();root=person.id
            db.add(CatalogueIdentity(entity_id=root,namespace='tmdb.person',external_id='42',source='tmdb'))
            db.add(Media(title='Movie actor',media_type=MediaType.person,tmdb_id=42,imdb_id='nm1'))
            await db.commit()
        self.assertEqual(await self.service.run(self.work_id),'ready')
        async with self.Session() as db:
            one=await catalogue.resolve_identity(db,'imdb.person','nm1')
            two=await catalogue.resolve_identity(db,'imdb.person','nm2')
            self.assertEqual(one.entity_id,root)
            self.assertNotEqual(two.entity_id,root)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueEntity).where(CatalogueEntity.kind=='person')),2)

    async def test_five_exact_namesakes_remain_five_people(self):
        self.source.credits.return_value=page([actor(f'nm{i}') for i in range(1,6)],5)
        await self.service.run(self.work_id)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueEntity).where(
                CatalogueEntity.kind=='person',CatalogueEntity.name=='Exact namesake')),5)

    async def test_title_refresh_does_not_retire_independent_person_connection_evidence(self):
        await self.service.run(self.work_id)
        async with self.Session() as db:
            person=CatalogueEntity(kind='person',name='Person-only participation')
            db.add(person);await db.flush()
            proof=CatalogueCredit(work_id=self.work_id,contributor_id=person.id,provider='imdb',role='actor',
                source_key='person:nm3:tt123:actor',scope='person',attributes={'source_active':True,'imdb_person_evidence':True})
            db.add(proof);await db.commit();proof_id=proof.id
        await self.due();self.source.credits.return_value=page([actor('nm1')],1)
        self.assertEqual(await self.service.run(self.work_id),'ready')
        async with self.Session() as db:
            self.assertTrue((await db.get(CatalogueCredit,proof_id)).attributes['source_active'])

    async def test_status_and_cached_admission_read_only_small_coverage_headers(self):
        await self.service.run(self.work_id)
        statements=[]
        def record(conn,cursor,statement,parameters,context,many):statements.append(statement)
        event.listen(self.engine.sync_engine,'before_cursor_execute',record)
        try:
            async with self.Session() as db:
                state=await request(db,self.work_id)
                self.assertTrue(state['complete'])
                self.assertFalse(state['pending'])
        finally:event.remove(self.engine.sync_engine,'before_cursor_execute',record)
        self.assertEqual(len(statements),1)
        self.assertNotIn('payload',statements[0])
        self.assertIn('coverage',statements[0])

    async def test_cancellation_releases_its_lease_without_losing_the_committed_cursor(self):
        entered=asyncio.Event()
        async def load(native,cursor):
            if cursor is None:return page([actor('nm1')],2,True,'next')
            entered.set();await asyncio.Event().wait()
        self.source.credits.side_effect=load
        running=asyncio.create_task(self.service._run(self.work_id))
        await entered.wait();running.cancel()
        with self.assertRaises(asyncio.CancelledError):await running
        async with self.Session() as db:
            job=await db.scalar(snapshot(JOB,self.work_id))
            self.assertIsNone(job.lease_token)
            self.assertEqual(job.payload['cursor'],'next')
        self.source.credits.side_effect=None
        self.source.credits.return_value=page([actor('nm2')],2)
        self.assertEqual(await self.service.run(self.work_id),'ready')
        self.assertEqual(self.source.credits.call_args.args,('tt123','next'))
