"""Real PostgreSQL contributor identity, private state and timeline pagination tests."""

import asyncio
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import HTTPStatusError, Request, Response
from sqlalchemy import event, func, select, update

import test_statistics_pg as fixture
from core.contributor_evidence import company_profile_key, evidence_key, now as evidence_now
from core.read_models import DocumentKey, read_document
from migrations.versions import mt108_read_model_foundation, mt116_movie_list_read_model, mt117_profile_list_inputs, mt132_screen_contributor_credits
from models import GlobalSettings, Media, User
from models.base import MediaType
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, ContributorEvidence
from models.tracking import TrackedEntry


@unittest.skipUnless(fixture.URL, "Requires explicit disposable statistics PostgreSQL")
class ContributorDetailsTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_membership_reuses_one_snapshot_for_people_studios_and_browse(self):
        from migrations.versions import mt156_screen_search_fast

        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                mt116_movie_list_read_model.upgrade()
                mt117_profile_list_inputs.upgrade()
                mt156_screen_search_fast.upgrade()
        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        async with self.Session.begin() as db:
            media = await db.get(Media, self.media_id)
            media.tmdb_data = {**media.tmdb_data, 'vote_count': 500, 'popularity': 80}
            media.poster_path = '/poster.jpg'
            key, config = company_profile_key(99)
            db.add(ContributorEvidence(kind=key[0], native_id=key[1], variant=key[2], config=config,
                payload={'complete': True, 'company_profile': {'id': 99, 'name': 'Fixture Studio'}},
                expires_at=evidence_now() + timedelta(days=1)))
            remote = CatalogueEntity(kind='movie', name='Remote work', attributes={'release_date': '1999-01-01'})
            db.add(remote)
            # The same provider number in the other media type does not establish a binding.
            db.add(Media(title='Different series', media_type=MediaType.series, tmdb_id=7001))
            await db.flush()
            remote_id = remote.id
            db.add(CatalogueIdentity(entity_id=remote_id, namespace='tmdb.movie', external_id='7001', source='tmdb'))
            for contributor_id, role in ((self.person_id, 'actor'), (self.studio_id, 'producer')):
                db.add(CatalogueCredit(work_id=remote_id, contributor_id=contributor_id, provider='tmdb',
                    source_key=f'remote-{role}', role=role))
        await self.login()
        profile = f'/tracking/profile/{self.viewer.username}/all/index'
        with patch('core.profile_list_read_model.enabled', return_value=True):
            first = await self.client.get(profile)
            self.assertEqual(first.status_code, 200, first.text)
            index = first.json()['canonical_membership']
            self.assertEqual(index['rows'], [[self.media_id, 'movie', 'completed', 8]])
            self.assertEqual((await self.client.get(profile)).json()['canonical_membership'], index)
            cases = (
                (f'/tracking/contributors/person/catalogue:{self.person_id}', {'role': 'actor'}),
                (f'/tracking/contributors/studio/catalogue:{self.studio_id}', {'source': 'local'}),
                ('/tracking/browse', {'source': 'local', 'q': 'Fixture movie', 'unfiltered': 'true'}),
            )
            for path, query in cases:
                await self.client.get(path, params=query)  # Build the public document.
                reads = []
                def capture(conn, cursor, statement, params, context, many):
                    if statement.lstrip().startswith(('SELECT', 'WITH')):
                        reads.append(statement)
                event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
                try:
                    normal = await self.client.get(path, params=query)
                    baseline = len(reads)
                    normal_sql = tuple(reads)
                    reads.clear()
                    slim = await self.client.get(path, params={**query, 'membership_revision': index['revision']})
                    saved = baseline - len(reads)
                finally:
                    event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
                self.assertEqual(slim.status_code, 200, slim.text)
                old, new = normal.json(), slim.json()
                if 'works' in new:
                    overlay = [sql for sql in normal_sql if 'media_favorites' in sql]
                    self.assertEqual(len(overlay), 1)
                    self.assertIn('ANY(s.media_ids)', overlay[0])
                    self.assertNotIn('screen_career_works', overlay[0])
                    self.assertIn('membership_work_ids', new, (path, new))
                    self.assertEqual(new['membership_work_ids'], [self.media_id])
                    self.assertEqual([w['key'] for w in new['works']], [w['key'] for w in old['works']])
                    self.assertEqual(len(new['works']), 2, (path, new['works']))
                    self.assertEqual(old['list_count'], 1)
                    self.assertIsNone(next(w for w in new['works'] if w['key'] == f'catalogue:{remote_id}')['id'])
                    self.assertTrue(all(w['entry'] is None for w in new['works']))
                    # The normal read now embeds the overlay in the same statement.
                    self.assertEqual((baseline, saved), (1, 0))
                    self.assertFalse(any('media_favorites' in sql for sql in reads))
                    outside = (await self.client.get(path, params={**query, 'list_scope': 'out'})).json()
                    self.assertEqual((outside['list_count'], outside['total']), (1, 1))
                    self.assertEqual([w['key'] for w in outside['works']], [f'catalogue:{remote_id}'])
                    inside = (await self.client.get(path, params={**query, 'list_scope': 'in', 'status': 'completed'})).json()
                    self.assertEqual((inside['list_count'], inside['total']), (1, 1))
                    self.assertEqual([(w['id'], w['entry']['status']) for w in inside['works']],
                                     [(self.media_id, 'completed')])
                else:
                    self.assertTrue(new['membership_reused'])
                    self.assertEqual(new['results'][0]['id'], old['results'][0]['id'])
                    self.assertEqual(new['results'][0]['backdrop'], old['results'][0]['backdrop'])
                    self.assertEqual(old['results'][0]['list_status'], 'completed')
                    self.assertGreaterEqual(saved, 1)
            async with self.Session.begin() as db:
                # Another session changes an editor field without touching the displayed status or score.
                await db.execute(update(TrackedEntry).values(notes='Edited in the other session')
                                 .where(TrackedEntry.user_id == self.user_id))
            for path, query in cases[:2]:
                page = (await self.client.get(path, params={**query, 'membership_revision': index['revision']})).json()
                self.assertNotIn('membership_work_ids', page)
                entry = next(work['entry'] for work in page['works'] if work['id'] == self.media_id)
                self.assertEqual((entry['status'], entry['score'], entry['notes']), ('completed', 8, 'Edited in the other session'))
            updated_index = (await self.client.get(profile)).json()['canonical_membership']
            async with self.Session.begin() as db:
                await db.execute(update(TrackedEntry).values(status='paused').where(TrackedEntry.user_id == self.user_id))
            for path, query in cases:
                stale = (await self.client.get(path, params={**query, 'membership_revision': updated_index['revision']})).json()
                self.assertNotIn('membership_work_ids', stale)
                self.assertNotIn('membership_reused', stale)
                self.assertEqual(next(w for w in (stale.get('works') or stale['results'])
                                      if w['id'] == self.media_id)['list_status'], 'paused')
            async with self.Session.begin() as db:
                # The full career must discard its old absence when a local match appears.
                new_media = Media(title='Previously remote movie', media_type=MediaType.movie, tmdb_id=7001)
                db.add(new_media)
                await db.flush()
                db.add(TrackedEntry(user_id=self.user_id, media_id=new_media.id, status='watching'))
                new_media_id = new_media.id
            current = (await self.client.get(profile)).json()['canonical_membership']
            for path, query in cases[:2]:
                result = await self.client.get(path, params={**query, 'membership_revision': current['revision']})
                self.assertEqual(result.status_code, 200, result.text)
                body = result.json()
                if 'membership_work_ids' in body:
                    self.assertIn(new_media_id, body['membership_work_ids'])
                else:
                    self.assertEqual(body['list_count'], 2)
                    self.assertEqual(next(w for w in body['works'] if w['id'] == new_media_id)['list_status'], 'watching')
            self.viewer = None
            self.assertNotIn('canonical_membership', (await self.client.get(profile)).json())

    async def test_person_defaults_to_known_department_then_distinct_work_count(self):
        async with self.Session() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            person.attributes = {**person.attributes, 'known_for_department': 'Acting'}
            film = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind == 'movie'))
            series = CatalogueEntity(kind='series', name='Directed Series', attributes={'first_air_date':'2019-01-01'})
            db.add(series)
            await db.flush()
            for work, role in [(film, 'director'), (series, 'director'), (series, 'writer')]:
                db.add(CatalogueCredit(work_id=work.id, contributor_id=person.id, provider='tmdb',
                    source_key=f'fixture-{role}', role=role, role_label=role.title()))
            await db.commit()
        await self.login()
        opening = (await self.request('person')).json()
        self.assertEqual((opening['primary_label'], opening['kind'], opening['role_options']), ('Actor', 'actor', ['actor', 'staff']))
        self.assertEqual([work['characters'] for work in opening['works']], [['Fixture Character']])
        staff = (await self.request('person', role='staff', media_type='series')).json()
        self.assertEqual([work['title'] for work in staff['works']], ['Directed Series'])
        self.assertEqual(staff['works'][0]['roles'], ['Director', 'Writer'])
        self.assertEqual(staff['works'][0]['characters'], [])
        async with self.Session() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            person.attributes = {}
            await db.commit()
        fallback = (await self.request('person')).json()
        self.assertEqual(fallback['kind'], 'staff')
        self.assertEqual(fallback['known_works'], 2)

    async def test_person_episode_credits_are_lazy_exact_and_paginate_seasons(self):
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='400', source='tmdb'))
            await db.commit()
        await self.login()
        self.key_mock.return_value = 'fixture'
        show = {'id': 700, 'seasons': [{'season_number': number} for number in range(1, 8)]}
        async def get_season(_series, number, **_):
            return {'season_number': number, 'episodes': [
                {'episode_number': 1, 'name': 'Owned', 'crew': [
                    {'id': 400, 'job': 'Director'}, {'id': 400, 'job': 'Director'}, {'id': 401, 'job': 'Writer'}]},
                {'episode_number': 2, 'name': 'Other', 'crew': [{'id': 401, 'job': 'Director'}]},
            ]}
        path = f'/tracking/contributors/person/catalogue:{self.person_id}/series/700/episode-credits'
        with patch('core.tmdb.get_show_light', AsyncMock(return_value=show)) as series_provider, \
             patch('core.tmdb.get_season', AsyncMock(side_effect=get_season)) as season_provider, \
             patch('core.tmdb.get_person', AsyncMock(return_value={'id':400, 'name':'Fixture Person'})), \
             patch('core.contributor_episodes.result_filters', AsyncMock(return_value={'min_runtime':0,'excluded_genres':[]})):
            await self.request('person')
            series_provider.assert_not_awaited()
            season_provider.assert_not_awaited()
            first = await self.client.get(path)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()['next_season'], 6)
            self.assertEqual(first.json()['episodes'], [
                {'season': number, 'episode': 1, 'title': 'Owned', 'roles': ['Director']} for number in range(1, 7)])
            self.assertEqual(season_provider.await_count, 6)
            last = (await self.client.get(path, params={'after_season': 6})).json()
            self.assertEqual(last, {'episodes': [{'season': 7, 'episode': 1, 'title': 'Owned', 'roles': ['Director']}], 'next_season': None})

    async def test_prepared_staff_episode_visibility_tracks_exact_archived_jobs(self):
        from core.season_archive import publish, season_record
        from scripts.sync_episode_seasons import entry
        show = dict(id=700, adult=False, genres=[], seasons=[
            dict(season_number=n, id=100+n) for n in range(1, 9)])

        def record(job):
            return season_record(700, 8, 108, dict(id=108, season_number=8, episodes=[
                dict(episode_number=1, name='Late', crew=[dict(id=400, job=job),
                    dict(id=400, job='Actor'), dict(id=401, job='Writer')])]))

        async with self.Session.begin() as db:
            series = CatalogueEntity(kind='series', name='Archive')
            db.add(series)
            await db.flush()
            db.add_all([CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='400', source='tmdb'),
                CatalogueIdentity(entity_id=series.id, namespace='tmdb.series', external_id='700', source='tmdb'),
                CatalogueCredit(work_id=series.id, contributor_id=self.person_id, provider='tmdb',
                                source_key='direct', role='director')])
            await publish(db, [dict(entry('series', 700, show), entity_id=series.id)])
        self.key_mock.return_value = None

        async def visible():
            response = await self.request('person', role='staff', media_type='series')
            self.assertEqual(response.status_code, 200, response.text)
            return next(row for row in response.json()['works'] if row['tmdb_id'] == 700).get('has_episode_credits', False)

        self.assertFalse(await visible())
        async with self.Session.begin() as db:
            await publish(db, [record('Writer')])
        self.assertTrue(await visible())
        with patch('core.season_archive.apply_episode_credits', side_effect=AssertionError('Rebuilt warm page')):
            self.assertTrue(await visible())
        path = f'/tracking/contributors/person/catalogue:{self.person_id}/series/700/episode-credits'
        with patch('core.tmdb.get_season', AsyncMock()) as fetch:
            result = await self.client.get(path, params={'local_only': True})
            self.assertEqual(result.json(), {'episodes': [dict(season=8, episode=1, title='Late', roles=['Writer'])],
                                             'next_season': None})
            fetch.assert_not_awaited()
        async with self.Session.begin() as db:
            await publish(db, [record('Thanks')])
        self.assertFalse(await visible())

    async def test_archive_404_requires_parent_confirmation_and_recovers(self):
        from core.season_archive import publish, series_header
        from scripts import sync_episode_seasons as sync
        show = dict(id=700, adult=False, genres=[], seasons=[dict(season_number=1, id=101)])
        async with self.Session.begin() as db:
            series = CatalogueEntity(kind='series', name='Archive')
            db.add(series)
            await db.flush()
            await publish(db, [dict(sync.entry('series', 700, show), entity_id=series.id)])
        worker = sync.Sync('fixture', 32)
        missing = HTTPStatusError('gone', request=Request('GET','https://example.test'), response=Response(404))
        with patch.object(sync, 'sessions', self.Session), patch.object(worker, 'season', AsyncMock(side_effect=missing)) as fetch, \
                patch.object(worker, 'request', AsyncMock(side_effect=[show, missing, show])):
            await worker.backfill()
            self.assertEqual(worker.failed, 1)
            await worker.backfill()
            await worker.backfill()
            self.assertEqual(fetch.await_count, 2)
            self.assertEqual(worker.failed, 1)
            async with self.Session() as db:
                self.assertEqual((await series_header(db, 700))['seasons'], [])
            await worker.reconcile_missing(700, [])
            async with self.Session() as db:
                self.assertEqual((await series_header(db, 700))['seasons'], show['seasons'])

    async def test_episode_archive_reads_only_missing_seasons(self):
        from core.season_archive import publish, season_record
        from scripts.sync_episode_seasons import changed_numbers, entry
        seasons = [{'season_number': n, 'id': 100+n} for n in range(3)]
        show = dict(id=700, adult=False, genres=[], seasons=seasons)
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='400', source='tmdb'))
            series = CatalogueEntity(kind='series', name='Archive')
            db.add(series)
            await db.flush()
            await publish(db, [dict(entry('series', 700, show), entity_id=series.id)])
            records = [season_record(700, n, 100+n, dict(id=100+n, season_number=n,
                episodes=[dict(episode_number=1, name='Local', crew=[dict(id=400+n, job='Director')])]))
                for n in range(3)]
            await publish(db, records[:2])
            await db.commit()
        await self.login()
        self.key_mock.return_value = 'fixture'
        path = f'/tracking/contributors/person/catalogue:{self.person_id}/series/700/episode-credits'
        with patch('core.tmdb.get_show_light', AsyncMock()) as header, patch('core.tmdb.get_season',
                AsyncMock(return_value=dict(id=102, season_number=2, episodes=[]))) as season:
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['episodes'], [dict(season=0, episode=1, title='Local', roles=['Director'])])
            self.assertEqual(season.await_count, 1)
            async with self.Session() as db:
                await publish(db, records)
                await db.commit()
            self.key_mock.return_value = None
            self.assertEqual((await self.client.get(path)).json(), response.json())
            header.assert_not_awaited()
            self.assertEqual(season.await_count, 1)
        history = {'changes': [{'key': 'season', 'items': [{'value': {'season_id': 100}}]}]}
        self.assertEqual(changed_numbers(history, {0: 100, 1: 101}, {0: 100, 1: 101, 2: 102}), {0, 2})
        from scripts import sync_episode_seasons as sync
        worker = sync.Sync('fixture', 32)
        with patch.object(sync, 'sessions', self.Session), patch.object(worker, 'season', AsyncMock(
                return_value=season_record(700, 0, 100, dict(id=100, season_number=0, episodes=[]),
                                           '2026-12-01'))) as fetch, patch.object(
                worker, 'request', AsyncMock(side_effect=[history, show, history, show])):
            await worker.backfill()
            fetch.assert_not_awaited()
            await worker.changed_series(700, '2026-12-01', '2026-12-02')
            await worker.changed_series(700, '2026-12-01', '2026-12-02')
            await worker.backfill()
            fetch.assert_awaited_once_with(700, 0, 100, '2026-12-01')
        with self.assertRaises(ValueError):
            season_record(700, 0, 100, dict(id=100, season_number=0, episodes=[dict(episode_number=1)]))
        from core.contributor_episodes import season_credits
        mixed = dict(id=100, season_number=0, episodes=[
            dict(show_id=700, episode_number=0, crew=[dict(id=400, job='Writer'), dict(id=None, job='Writer')]),
            dict(show_id=701, episode_number=1, crew=[dict(id=400, job='Director')])])
        record = season_record(700, 0, 100, mixed)
        self.assertEqual(record['payload']['by_person'], {'400': [[0, '', ['Writer']]]})
        self.assertEqual(record['coverage']['foreign_episodes'], 1)
        self.assertEqual(season_credits(mixed, 0, 400, 100, 700),
                         [dict(season=0, episode=0, title='', roles=['Writer'])])
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            progress = sync.SeasonProgress(Path(folder) / 'status.json')
            await progress.reconcile(self.Session)
            self.assertEqual((progress.target, progress.saved, progress.episodes), (3, 3, 2))
            progress.samples.clear()
            progress.samples.append((0, 0))
            with patch('core.season_progress.time', monotonic=lambda: 30):
                progress.emit('scanning', force=True)
            self.assertEqual(json.loads(progress.path.read_text())['rate_per_sec'], 0.1)
            progress.emit('complete', force=True)
            self.assertEqual(json.loads(progress.path.read_text())['rate_per_sec'], 0)

    async def test_studio_share_uses_known_public_works_from_a_parked_search_sample(self):
        from datetime import timedelta
        from core import contributor_evidence as evidence
        from core.contributor_details import contributor_page
        from models.catalogue import ContributorEvidence
        filters = {'min_runtime': 0, 'excluded_genres': []}
        key, config = evidence.evidence_key('studio', 913321, filters, True)
        self.key_mock.return_value = 'fixture'
        raw = {'id': 913321, 'media_type': 'movie', 'title': 'Public observed work',
            'release_date': '2025-01-01', 'runtime': 90, 'backdrop_path': '/observed.jpg'}
        async with self.Session() as db:
            db.add(ContributorEvidence(kind=key[0], native_id=key[1], variant=key[2], config=config,
                payload={'works': [raw, {**raw, 'id': 913322, 'adult': True},
                    {**raw, 'id': 913323, 'release_date': '2099-01-01'}],
                    'complete': False, 'pages': {'movie': 2, 'series': None}},
                expires_at=evidence.now() + timedelta(days=7)))
            await db.commit()
            with patch('core.contributor_details.resolve_contributor', AsyncMock(return_value=(None, 913321, {}))), \
                 patch('core.tmdb.get_company', AsyncMock(return_value={'id': 913321, 'name': 'Public observed studio'})):
                data = await contributor_page(db, None, kind='studio', key='tmdb:913321', sharing=True)
            self.assertEqual(data['share_summary']['movies'], 1)
            self.assertEqual(data['share_summary']['series'], 0)
            self.assertIsNone((await db.get(ContributorEvidence, key)).next_attempt_at)

    async def test_portraits_are_lazy_and_obey_anonymous_catalog_access(self):
        path=f'/tracking/contributors/person/catalogue:{self.person_id}/images'
        self.viewer=None
        async with self.Session() as db:
            settings=await db.get(GlobalSettings,1)
            settings.enable_logged_out_navigation=False
            await db.commit()
        self.assertEqual((await self.client.get(path)).status_code,401)
        async with self.Session() as db:
            settings=await db.get(GlobalSettings,1)
            settings.enable_logged_out_navigation=True
            await db.commit()
        self.key_mock.return_value='fixture'
        raw={'id':42,'profiles':[{'file_path':'/portrait.jpg','aspect_ratio':.667}]}
        with patch('core.contributor_images.resolve_contributor',AsyncMock(return_value=(None,42))), \
             patch('core.tmdb.get_person',AsyncMock(return_value={'id':42,'name':'Fixture'})), \
             patch('core.tmdb.get_person_images',AsyncMock(return_value=raw)) as provider:
            await self.request('person')
            provider.assert_not_awaited()
            response=await self.client.get(path)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['posters'],['https://image.tmdb.org/t/p/original/portrait.jpg'])
            self.assertEqual(response.headers['cache-control'],'private, no-store')
            provider.assert_awaited_once()
        self.assertEqual((await self.client.get(path.replace('/person/','/studio/'))).status_code,422)

    async def test_reviewed_studio_group_unions_credits_without_merging_historical_identities(self):
        from core.contributor_search import local_matches
        from core.studio_discovery import verified_studios
        async with self.Session() as db:
            root = CatalogueEntity(kind='organization', name='DC', attributes={})
            branch = CatalogueEntity(kind='organization', name='DC Entertainment', attributes={})
            historical = CatalogueEntity(kind='organization', name='DC Films', attributes={})
            current = CatalogueEntity(kind='organization', name='DC Studios', attributes={})
            exclusive = CatalogueEntity(kind='movie', name='Branch Film', attributes={'release_date':'2024-01-01'})
            old_work = CatalogueEntity(kind='movie', name='Historical Film', attributes={'release_date':'2018-01-01'})
            new_work = CatalogueEntity(kind='movie', name='Current Film', attributes={'release_date':'2025-01-01'})
            db.add_all([root,branch,historical,current,exclusive,old_work,new_work]); await db.flush()
            for entity, native in [(root,429),(branch,9993),(historical,128064),(current,184898)]:
                db.add(CatalogueIdentity(entity_id=entity.id,namespace='tmdb.company',external_id=str(native),source='tmdb'))
            shared = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind=='movie',CatalogueEntity.name=='Fixture movie'))
            for work in (shared,exclusive,old_work,new_work):
                work.attributes={**(work.attributes or {}),'vote_count':500,'popularity':80,
                    'release_date':(work.attributes or {}).get('release_date','2020-01-01')}
            for company, work in [(root,shared),(branch,shared),(branch,exclusive),(historical,old_work),(current,new_work)]:
                db.add(CatalogueCredit(work_id=work.id,contributor_id=company.id,provider='tmdb',source_key=f'{company.id}-{work.id}',role='producer'))
            await db.commit()
            rows = (await local_matches(db,'DC Entertainment','studio'))['studio']
            grouped, _ = await verified_studios(db,None,rows,None)
            self.assertEqual(len(grouped),1)
            self.assertEqual(grouped[0]['name'],'DC Entertainment')
            self.assertEqual(grouped[0]['url'],'/studio/tmdb:429')
        for native in [429,9993]:
            response=await self.request('studio',f'tmdb:{native}')
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual({row['title'] for row in response.json()['works']},{'Fixture movie','Branch Film'})
            self.assertEqual(len(response.json()['works']),2)
        for native, name in [(128064,'Historical Film'),(184898,'Current Film')]:
            response=await self.request('studio',f'tmdb:{native}')
            self.assertEqual([row['title'] for row in response.json()['works']],[name])

    async def test_quick_search_uses_canonical_roles_studio_pages_and_literal_names(self):
        from core.contributor_search import local_matches
        async with self.Session() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            person.name = 'Search Person'
            db.add(CatalogueIdentity(entity_id=person.id, namespace='tmdb.person', external_id='777', source='tmdb'))
            alias = CatalogueEntity(kind='person', name='Search Old Name', canonical_person_id=person.id, attributes={})
            db.add(alias); await db.flush()
            work = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind == 'movie'))
            db.add(CatalogueCredit(work_id=work.id, contributor_id=alias.id, provider='tmdb', source_key='search-director', role='director', role_label='Director'))
            studio = await db.get(CatalogueEntity, self.studio_id)
            studio.name = 'Search Studio'
            network = CatalogueEntity(kind='organization', name='Search Network', attributes={})
            archive = CatalogueEntity(kind='person', name='Search Archive', attributes={})
            db.add_all([network,archive]); await db.flush()
            db.add(CatalogueCredit(work_id=work.id, contributor_id=network.id, provider='tmdb', source_key='search-network', role='network'))
            db.add(CatalogueCredit(work_id=work.id, contributor_id=archive.id, provider='tmdb', source_key='search-archive', role='actor', character_label='Self (archive footage)'))
            await db.commit()
            data = await local_matches(db, 'Search', 'all')
            self.assertEqual([row['key'] for row in data['actor']], [f'catalogue:{person.id}'])
            self.assertEqual([row['key'] for row in data['staff']], [f'catalogue:{person.id}'])
            self.assertEqual([row['key'] for row in data['studio']], [f'catalogue:{studio.id}'])
            self.assertEqual(data['staff'][0]['url'], f'/person/catalogue:{person.id}')
            alias_data = await local_matches(db, 'Old Name', 'actor')
            self.assertEqual(alias_data['actor'][0]['name'], 'Search Person')
            self.assertFalse(alias_data['staff'])
            self.assertEqual(await local_matches(db, '%', 'all'), {'actor': [], 'staff': [], 'studio': []})

    async def test_quick_search_recovers_misspelled_people_and_preserves_namesakes(self):
        from core.contributor_search import _candidate_cache
        from dependencies import get_current_user

        _candidate_cache._store.clear()
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
        async with self.Session() as db:
            director = await db.get(CatalogueEntity, self.person_id)
            director.name = 'Christopher Nolan'
            db.add(CatalogueIdentity(entity_id=director.id, namespace='tmdb.person', external_id='777', source='tmdb'))
            director.attributes = {'known_for_department': 'Directing'}
            alias = CatalogueEntity(kind='person', name='Christopher Nolan', canonical_person_id=director.id)
            actor = CatalogueEntity(kind='person', name='Christopher Nolan', attributes={'known_for_department': 'Acting'})
            db.add_all([alias, actor])
            await db.flush()
            actor_id = actor.id
            db.add(CatalogueIdentity(entity_id=actor_id, namespace='tmdb.person', external_id='778', source='tmdb'))
            work = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind == 'movie'))
            db.add_all([
                CatalogueCredit(work_id=work.id, contributor_id=alias.id, provider='tmdb',
                    source_key='nolan-director', role='director', role_label='Director'),
                CatalogueCredit(work_id=work.id, contributor_id=actor.id, provider='tmdb',
                    source_key='nolan-actor', role='actor', character_label='Fixture Namesake'),
            ])
            await db.commit()

        await self.login()
        for term in ('Christopher Nolan', 'Christpher Nolan'):
            response = await self.client.get('/tracking/quick-search/contributors', params={
                'q': term, 'kind': 'people', 'work_domain': 'movies_series', 'group_people': True,
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([(row['key'], row['roles']) for row in response.json()['results']['people']], [
                (f'catalogue:{self.person_id}', ['Director']),
                (f'catalogue:{actor_id}', ['Actor']),
            ])

    async def test_cast_completeness_uses_historical_payload_without_dropping_partial_fallback(self):
        from core.screen_cast import complete_cast_works
        from models.catalogue import MetadataSnapshot
        async with self.Session() as db:
            work = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind == 'movie'))
            snapshot = MetadataSnapshot(provider='tmdb', kind='movie', external_id='cast-coverage',
                entity_id=work.id, coverage={'credits_complete':False},
                payload={'credits':{'cast':[], 'crew':[]}})
            db.add(snapshot); await db.commit()
            self.assertIn(work.id, await complete_cast_works(db, {work.id}))
            snapshot.payload = {'credits':{'cast':[]}}
            await db.commit()
            self.assertNotIn(work.id, await complete_cast_works(db, {work.id}))
            snapshot.kind = 'series'
            snapshot.payload = {'credits':{'cast':[], 'crew':[]}}
            await db.commit()
            self.assertNotIn(work.id, await complete_cast_works(db, {work.id}))
            snapshot.payload = {'aggregate_credits':{'cast':[], 'crew':[]}}
            await db.commit()
            self.assertIn(work.id, await complete_cast_works(db, {work.id}))

    async def test_unlinked_tvdb_cast_uses_tmdb_profile_and_keeps_role_artwork(self):
        from core.media_details import work_details
        from core.statistics_actors import load_actors
        async with self.Session() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            work = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.kind == 'movie'))
            original = await db.scalar(select(CatalogueCredit).where(
                CatalogueCredit.work_id == work.id, CatalogueCredit.contributor_id == person.id,
                CatalogueCredit.role == 'actor'))
            original.provider = 'tmdb'
            original.character_image_url = None
            alias = CatalogueEntity(kind='person', name=person.name, attributes={})
            db.add(alias); await db.flush()
            db.add(CatalogueCredit(work_id=work.id, contributor_id=alias.id, provider='tvdb',
                source_key='unlinked-role', role='actor', character_label=original.character_label,
                character_image_url='https://example.test/role.jpg'))
            await db.commit()
            details = await work_details(db, work, extras=False)
            actors = [p for p in details['people'] if p['kind'] == 'actor']
            self.assertEqual(len(actors), 1)
            self.assertEqual(actors[0]['id'], person.id)
            self.assertEqual(actors[0]['character_image'], 'https://example.test/role.jpg')
            self.assertEqual(actors[0]['url'], f'/actors/catalogue:{person.id}')
            facts = [{'listed':True, 'entity_id':work.id, 'media':[], 'kind':'movie'}]
            await load_actors(db, facts)
            self.assertEqual({a['key'] for a in facts[0]['actors']}, {f'catalogue:{person.id}'})
            self.assertTrue(any(a['character_image'] == 'https://example.test/role.jpg' for a in facts[0]['actors']))
            self.assertIsNone(alias.canonical_person_id)

    async def test_account_result_filters_apply_to_works_and_preserve_cached_credits(self):
        from models import UserProfileData
        self.result_policy.stop()
        await self.login()
        async with self.Session() as db:
            profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user_id))
            profile.excluded_categories = [99]
            for i, votes in enumerate((249, 250, 500)):
                work = CatalogueEntity(kind='movie', name=f'Votes {votes}', attributes={'vote_count': votes, 'release_date': f'202{i}-01-01',
                                      'runtime': 2 if votes == 500 else 30, 'genres': ['Documentary'] if votes == 249 else ['Drama']})
                db.add(work); await db.flush()
                db.add(CatalogueCredit(work_id=work.id, contributor_id=self.person_id, provider='tmdb', source_key=f'votes-{votes}', role='actor'))
            await db.commit()
            count = await db.scalar(select(func.count()).select_from(CatalogueCredit))
        data = (await self.request()).json()
        self.assertEqual([row['title'] for row in data['works']], ['Votes 250', 'Fixture movie'])
        async with self.Session() as db:
            profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user_id))
            profile.minimum_movie_runtime = 0
            profile.excluded_categories = []
            await db.commit()
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueCredit)), count)
        self.assertEqual((await self.request()).json()['total'], 4)

    async def test_verified_person_backfill_unifies_old_urls_credits_and_role_artwork(self):
        from core.person_identity_backfill import backfill_person_identities
        from core.media_details import work_details
        from core.screen_characters import project_characters
        async with self.Session() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            alias = CatalogueEntity(kind='person', name=person.name,
                # Exercise the generation bump that retries profiles inspected
                # before TVDB exposed their authoritative remote IDs.
                attributes={'birthday':'1970-01-01', 'person_identity_version':1},
                protected_fields=['attributes.birthday'])
            db.add(alias); await db.flush()
            alias_id = alias.id
            db.add_all([CatalogueIdentity(entity_id=person.id, namespace='tmdb.person', external_id='77', source='tmdb'),
                        CatalogueIdentity(entity_id=alias.id, namespace='tvdb.person', external_id='88', source='tvdb')])
            work_id = await db.scalar(select(CatalogueEntity.id).where(CatalogueEntity.kind == 'movie'))
            db.add_all([CatalogueCredit(work_id=work_id, contributor_id=alias.id, provider='tvdb', source_key='alias-director', role='contributor', role_label='Director'),
                        CatalogueCredit(work_id=work_id, contributor_id=alias.id, provider='tvdb', source_key='alias-cast', role='actor', character_label='Fixture Character', character_image_url='https://example.test/role.jpg')])
            await db.flush(); await project_characters(db, work_id); await db.commit()
            before = list((await db.execute(select(CatalogueCredit.id, CatalogueCredit.contributor_id, CatalogueCredit.screen_character_id).order_by(CatalogueCredit.id))).all())
            raw = {'id':88, 'remoteIds':[{'sourceName':'TheMovieDB.com', 'id':'77'}]}
            with patch('core.person_identity_backfill.tvdb.get_person', AsyncMock(return_value=raw)) as fetch:
                result = await backfill_person_identities(db, 'fixture')
                self.assertEqual((result['bridged'], result['aliases'], result['failed']), (1,1,0))
                self.assertEqual((await backfill_person_identities(db, 'fixture'))['examined'], 0)
                fetch.assert_awaited_once()
            self.assertEqual((await db.get(CatalogueEntity, alias_id)).canonical_person_id, self.person_id)
            self.assertEqual(before, list((await db.execute(select(CatalogueCredit.id, CatalogueCredit.contributor_id, CatalogueCredit.screen_character_id).order_by(CatalogueCredit.id))).all()))
            details = await work_details(db, await db.get(CatalogueEntity, work_id))
            self.assertEqual({p['id'] for p in details['people']}, {self.person_id})
            actor = next(p for p in details['people'] if p['kind'] == 'actor')
            self.assertIn('https://example.test/role.jpg', actor['character_images'])
        old = (await self.request('staff', f'catalogue:{alias_id}')).json()
        canonical = (await self.request('staff')).json()
        self.assertEqual(old['key'], f'catalogue:{self.person_id}')
        self.assertEqual(old['works'], canonical['works'])
        self.assertEqual(old['works'][0]['roles'], ['Director'])

    async def test_scheduled_tvdb_bridge_uses_provider_lane_and_commits(self):
        from contextlib import asynccontextmanager
        from core import scheduler
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='tvdb.person', external_id='88', source='tvdb'))
            await db.commit()

        @asynccontextmanager
        async def lane(provider):
            self.assertEqual(provider, 'tvdb')
            yield

        raw = {'id':88, 'remoteIds':[{'sourceName':'IMDB','id':'nm77'}]}
        with patch('db.AsyncSessionLocal', self.Session), patch.object(scheduler, '_tvdb_key', AsyncMock(return_value='fixture')), \
                patch('core.catalogue_providers.ProviderHTTP.lane', side_effect=lane) as admission, \
                patch('core.person_identity_backfill.tvdb.get_person', AsyncMock(return_value=raw)), \
                patch.object(scheduler, 'asyncio') as clock:
            clock.sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
            with self.assertRaises(asyncio.CancelledError):
                await scheduler._person_identity_refresher()
            self.assertEqual([call.args[0] for call in clock.sleep.await_args_list], [120, 900])
            admission.assert_called_once_with('tvdb')
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(CatalogueIdentity.entity_id).where(
                CatalogueIdentity.namespace == 'imdb.person')), self.person_id)

    async def test_backfill_prioritizes_namesakes_within_window_without_merging_by_name(self):
        from core.person_identity_backfill import backfill_person_identities
        async with self.Session() as db:
            root = await db.get(CatalogueEntity, self.person_id)
            db.add(CatalogueIdentity(entity_id=root.id, namespace='tmdb.person', external_id='77', source='tmdb'))
            for native, name in [('10', 'Unrelated'), ('20', root.name.upper()), ('30', 'Later')]:
                person = CatalogueEntity(kind='person', name=name, attributes={'person_identity_version': 2})
                db.add(person)
                await db.flush()
                db.add(CatalogueIdentity(entity_id=person.id, namespace='tvdb.person', external_id=native, source='tvdb'))
            await db.commit()
            with patch('core.person_identity_backfill.tvdb.get_person', AsyncMock(return_value={'id':20})) as fetch:
                result = await backfill_person_identities(db, 'fixture', limit=1, through='20')
                fetch.assert_awaited_once_with(20, 'fixture')
                self.assertEqual((result['unavailable'], result['aliases']), (1, 0))
                fetch.return_value = None
                self.assertEqual((await backfill_person_identities(db, 'fixture', after='20'))['failed'], 1)
                fetch.assert_awaited_with(30, 'fixture')
                self.assertEqual((await backfill_person_identities(db, 'fixture', after='10'))['examined'], 0)

    async def test_tvdb_imdb_bridge_and_unclaimed_conflict(self):
        from core.person_identity_backfill import backfill_person_identities
        async with self.Session() as db:
            alias = CatalogueEntity(kind='person', name='Alternate spelling', attributes={})
            db.add(alias)
            await db.flush()
            db.add_all([CatalogueIdentity(entity_id=alias.id, namespace='tvdb.person', external_id='88', source='tvdb'),
                        CatalogueIdentity(entity_id=self.person_id, namespace='imdb.person', external_id='nm77', source='imdb')])
            await db.commit()
            raw = {'id':88, 'remoteIds':[{'sourceName':'IMDB','id':'nm77'}]}
            with patch('core.person_identity_backfill.tvdb.get_person', AsyncMock(return_value=raw)):
                result = await backfill_person_identities(db, 'fixture')
                self.assertEqual((result['bridged'], result['aliases']), (1, 1))
                await db.refresh(alias)
                self.assertEqual(alias.canonical_person_id, self.person_id)
                raw['remoteIds'][0]['id'] = 'nm99'
                self.assertEqual((await backfill_person_identities(db, 'fixture', native=88))['failed'], 1)
                self.assertIsNone(await db.scalar(select(CatalogueIdentity.id).where(CatalogueIdentity.external_id=='nm99')))

    async def test_person_backfill_rejects_mismatched_provider_ids_and_contradictory_links(self):
        from core.person_identity_backfill import backfill_person_identities
        async with self.Session() as db:
            alias = CatalogueEntity(kind='person', name='Similar name', attributes={})
            db.add(alias); await db.flush()
            db.add_all([CatalogueIdentity(entity_id=alias.id, namespace='tvdb.person', external_id='88', source='tvdb'),
                        CatalogueIdentity(entity_id=alias.id, namespace='tmdb.person', external_id='99', source='tmdb'),
                        CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='77', source='tmdb')])
            await db.commit()
            for raw in ({'id':89, 'remoteIds':[{'sourceName':'TheMovieDB.com','id':'77'}]},
                        {'id':88, 'remoteIds':[{'sourceName':'TheMovieDB.com','id':'77'}]}):
                with patch('core.person_identity_backfill.tvdb.get_person', AsyncMock(return_value=raw)):
                    self.assertEqual((await backfill_person_identities(db, 'fixture', native=88))['failed'],1)
                await db.refresh(alias)
                self.assertIsNone(alias.canonical_person_id)
                self.assertEqual(await db.scalar(select(CatalogueIdentity.entity_id).where(CatalogueIdentity.namespace=='tvdb.person')), alias.id)

    async def test_non_work_roles_filter_local_and_remote_before_merging_and_pagination(self):
        async with self.Session() as db:
            for index, role in enumerate(('Thanks','Original Idea','Director')):
                work = CatalogueEntity(kind='movie', name=f'Credit {index}', attributes={'release_date':f'202{index}-01-01'})
                db.add(work); await db.flush()
                db.add(CatalogueCredit(work_id=work.id, contributor_id=self.person_id, provider='tmdb', source_key=f'job-{index}', role='contributor', role_label=role))
            await db.commit()
        local = (await self.request('staff')).json()
        self.assertEqual([w['title'] for w in local['works']], ['Credit 2'])
        self.key_mock.return_value = 'fixture'
        raw = {'id':77,'name':'Person','combined_credits':{'crew':[
            {'id':100,'media_type':'movie','title':'Thanks only','job':'Special Thanks'},
            {'id':101,'media_type':'movie','title':'Idea only','job':'Idea'},
            {'id':102,'media_type':'movie','title':'Directed','job':'Director'}], 'cast':[
            {'id':103,'media_type':'movie','title':'Uncredited','character':'Man (uncredited)'},
            {'id':104,'media_type':'movie','title':'Archive','character':'Self (archive footage)'},
            {'id':105,'media_type':'movie','title':'Credited','character':'Named role'}]}}
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value=raw)):
            self.assertEqual([w['title'] for w in (await self.request('staff','tmdb:77')).json()['works']], ['Directed'])
            self.assertEqual([w['title'] for w in (await self.request('actor','tmdb:77')).json()['works']], ['Credited'])

    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                mt108_read_model_foundation.upgrade()
                from migrations.versions import mt145_contributor_tabs, mt147_read_model_push_invalidation, mt148_read_model_push_all
                mt147_read_model_push_invalidation.upgrade()
                mt132_screen_contributor_credits.upgrade()
                mt145_contributor_tabs.upgrade()
                mt148_read_model_push_all.upgrade()
        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        self.result_policy = patch('core.contributor_details.result_filters', AsyncMock(return_value={'min_runtime':0,'excluded_genres':[]}))
        self.result_policy.start()
        self.addCleanup(self.result_policy.stop)
        self.keys = patch('core.contributor_details.settings_store.get_user_tmdb_key', AsyncMock(return_value=None))
        self.key_mock = self.keys.start()
        self.addCleanup(self.keys.stop)
        async with self.Session() as db:
            self.person_id = await db.scalar(select(CatalogueEntity.id).where(CatalogueEntity.kind == 'person'))

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def login(self):
        async with self.Session() as db:
            self.viewer = await db.get(User, self.user_id)

    async def request(self, kind='actor', key=None, **params):
        return await self.client.get(f'/tracking/contributors/{kind}/{key or "catalogue:" + str(self.person_id)}', params=params)

    async def test_cold_shell_defers_build_until_panel_then_reuses_career(self):
        from core import contributor_career
        for kind, identifier in [('person', self.person_id), ('studio', self.studio_id)]:
            key = f'catalogue:{identifier}'
            with patch.object(contributor_career, 'build', wraps=contributor_career.build) as build:
                first = await self.request(kind, key, defer_cold=True, include_tab_snapshot=True)
                self.assertEqual(first.status_code, 202, first.text)
                self.assertEqual(first.headers['cache-control'], 'private, no-store')
                build.assert_not_awaited()
                panel = await self.request(kind, key, include_tab_snapshot=True)
                self.assertEqual(panel.status_code, 200, panel.text)
                self.assertTrue(panel.json()['works'])
                build.assert_awaited_once()
                warm = await self.request(kind, key, defer_cold=True, include_tab_snapshot=True)
                self.assertEqual(warm.status_code, 200, warm.text)
                self.assertEqual(warm.json()['works'], panel.json()['works'])
                build.assert_awaited_once()

    async def test_prepared_person_credits_follow_moves_and_work_edits_offline(self):
        async with self.Session() as db:
            old = CatalogueEntity(kind='person', name='Old contributor')
            new = CatalogueEntity(kind='person', name='New contributor')
            work = CatalogueEntity(kind='movie', name='Original work')
            db.add_all([old, new, work])
            await db.flush()
            db.add_all([CatalogueIdentity(entity_id=old.id, namespace='tmdb.person', external_id='1811', source='tmdb'),
                        CatalogueIdentity(entity_id=new.id, namespace='tmdb.person', external_id='1812', source='tmdb')])
            credit = CatalogueCredit(work_id=work.id, contributor_id=old.id,
                provider='tmdb', source_key='credit', role='actor', character_label='Lead')
            db.add(credit)
            await db.commit()
            old_id, new_id, work_id, credit_id = old.id, new.id, work.id, credit.id

        async def titles(entity_id):
            result = await self.request(key=f'catalogue:{entity_id}')
            return result.status_code, [work['title'] for work in result.json().get('works', [])]

        self.key_mock.return_value = 'fixture-provider'
        offline = AsyncMock(side_effect=RuntimeError('offline'))
        patcher = patch('core.contributor_details.tmdb.get_person', offline)
        patcher.start()
        self.addCleanup(patcher.stop)
        key = DocumentKey('screen_contributor', str(old_id), 'credits', 1)
        self.assertEqual(await titles(old_id), (200, ['Original work']))
        self.assertEqual(await titles(old_id), (200, ['Original work']))
        self.assertEqual(await titles(new_id), (200, []))
        self.assertEqual(offline.await_count, 2)
        async with self.Session() as db:
            document = await read_document(db, key, allow_stale=False)
            self.assertEqual(document.payload['works'][0]['characters'], ['Lead'])
            (await db.get(CatalogueCredit, credit_id)).contributor_id = new_id
            await db.commit()
            self.assertIsNone(await read_document(db, key, allow_stale=False))
        self.assertEqual(await titles(old_id), (200, []))
        self.assertEqual(await titles(new_id), (200, ['Original work']))
        async with self.Session() as db:
            (await db.get(CatalogueEntity, work_id)).name = 'Corrected work'
            await db.commit()
        self.assertEqual(await titles(new_id), (200, ['Corrected work']))
        async with self.Session() as db:
            (await db.get(CatalogueEntity, new_id)).canonical_person_id = old_id
            await db.commit()
        self.assertEqual(await titles(old_id), (200, ['Corrected work']))
        self.assertEqual(await titles(new_id), (200, ['Corrected work']))
        by_provider = await self.request(key='tmdb:1812')
        self.assertEqual(by_provider.json()['key'], f'catalogue:{old_id}')
        self.assertEqual([row['title'] for row in by_provider.json()['works']], ['Corrected work'])
        async with self.Session() as db:
            await db.delete(await db.get(CatalogueCredit, credit_id))
            await db.commit()
        self.assertEqual(await titles(old_id), (200, []))

    async def test_complete_provider_profile_survives_provider_outage(self):
        profile = {'id': 711, 'name': 'Prepared person', 'imdb_id': 'nm711',
                   'biography': 'Saved biography', 'profile_path': None, 'combined_credits': {
                       'cast': [{'id': 1711, 'title': 'First film', 'media_type': 'movie'}], 'crew': []}}
        self.key_mock.return_value = 'fixture-provider'
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value=profile)) as fetch:
            initial = await self.request('person', 'tmdb:711')
            fetch.assert_awaited_once()
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()['description'], 'Saved biography')
        self.assertIsNone(initial.json()['image'])
        self.assertTrue(initial.json()['key'].startswith('catalogue:'))
        async with self.Session() as db:
            from core.read_models import DocumentKey, read_document
            prepared = await read_document(db, DocumentKey('screen_contributor', str(initial.json()['key'].removeprefix('catalogue:')), 'credits', 1), allow_stale=False)
            self.assertIsNotNone(prepared)
        self.key_mock.reset_mock()
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(side_effect=RuntimeError)) as fetch:
            repeated = await self.request('person', initial.json()['key'])
            fetch.assert_not_awaited()
        self.key_mock.assert_not_awaited()
        self.assertEqual(repeated.json(), initial.json())
        async with self.Session() as db:
            await db.execute(update(ContributorEvidence).where(ContributorEvidence.native_id == 711)
                             .values(expires_at=evidence_now() - timedelta(seconds=1)))
            await db.commit()
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(side_effect=RuntimeError)) as fetch:
            due = await asyncio.gather(*(self.request('person', 'tmdb:711') for _ in range(3)))
            self.assertTrue(all(result.json() == initial.json() for result in due))
            fetch.assert_not_awaited()
        async with self.Session() as db:
            scheduled = await db.scalar(select(ContributorEvidence.next_attempt_at).where(ContributorEvidence.native_id == 711))
        self.assertIsNotNone(scheduled)

    async def test_portrait_refresh_reuses_verified_fallback_and_preserves_a_protected_choice(self):
        from core import contributor_evidence as evidence

        fallback = 'https://m.media-amazon.com/images/M/fixture._V1_.jpg'
        current = 'https://image.tmdb.org/t/p/w185/new.jpg'
        profile = {'id': 711, 'name': 'Fixture person', 'imdb_id': 'nm711', 'profile_path': None,
                   'combined_credits': {'cast': [], 'crew': []}}
        async with self.Session.begin() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            person.image_url = fallback
            person.field_sources = {'image_url': 'imdb'}
            db.add_all([CatalogueIdentity(entity_id=self.person_id, namespace=namespace, external_id=native, source='tmdb')
                        for namespace, native in [('tmdb.person', '711'), ('imdb.person', 'nm711')]])

        key, _ = evidence_key('person', 711, {}, True)
        request = Request('GET', 'https://api.themoviedb.org/3/person/711')
        denial = HTTPStatusError('Forbidden', request=request, response=Response(403))
        self.key_mock.return_value = 'fixture-provider'
        with patch('core.tmdb.get_person', AsyncMock(side_effect=[
                profile, denial, TimeoutError(), {**profile, 'profile_path': '/new.jpg'}])) as fetch:
            first = await self.request('person')
            self.assertEqual(first.json()['image'], fallback)
            self.assertEqual((await self.request('person')).json()['image'], fallback)
            fetch.assert_awaited_once()
            async with self.Session.begin() as db:
                row = await db.get(ContributorEvidence, key)
                observation = row.payload['person_portrait']
                self.assertEqual(observation['state'], 'missing')
                row.expires_at = evidence_now() - timedelta(seconds=1)
            self.assertEqual((await self.request('person')).json()['image'], fallback)
            for state in ('permission_denied', 'unavailable'):
                self.assertEqual(await evidence.run_batch(self.Session), 1)
                async with self.Session.begin() as db:
                    row = await db.get(ContributorEvidence, key)
                    self.assertEqual(row.payload['person_portrait'], observation)
                    self.assertEqual(row.payload['person_portrait_error']['state'], state)
                    row.next_attempt_at = evidence_now() - timedelta(seconds=1)
            self.assertEqual(await evidence.run_batch(self.Session), 1)
            async with self.Session.begin() as db:
                row = await db.get(ContributorEvidence, key)
                self.assertEqual(row.payload['person_portrait']['state'], 'available')
                self.assertNotIn('person_portrait_error', row.payload)
            self.assertEqual((await self.request('person')).json()['image'], current)
            async with self.Session.begin() as db:
                person = await db.get(CatalogueEntity, self.person_id)
                person.protected_fields = ['image_url']
                person.image_url = None
            self.assertIsNone((await self.request('person')).json()['image'])
            self.assertEqual(fetch.await_count, 4)

    async def test_one_prepared_career_serves_different_category_preferences(self):
        from core.contributor_career import document_key
        from models.profile import UserProfileData

        await self.login()
        self.keys.stop()
        self.result_policy.stop()
        from models.users import UserSettings

        async with self.Session() as db:
            db.add(UserSettings(user_id=self.user_id, tmdb_api_key='fixture'))
            prefs = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user_id))
            prefs.minimum_movie_runtime = 0
            prefs.excluded_categories = [99]
            await db.commit()
        movies = [
            {'id': 100, 'title': 'Newest film', 'release_date': '2025-01-01'},
            {'id': 101, 'title': 'Documentary', 'release_date': '2024-01-01', 'genre_ids': [99]},
            {'id': 102, 'title': 'Older film', 'release_date': '2023-01-01'},
            {'id': 103, 'title': 'Adult film', 'release_date': '2022-01-01', 'adult': True},
        ]
        profile = {'id': 771, 'name': 'Fixture person', 'combined_credits': {
            'cast': [dict(work, media_type='movie', vote_average=8) for work in movies], 'crew': []}}
        with patch('core.tmdb.get_person', AsyncMock(return_value=profile)) as fetch:
            self.assertEqual((await self.request('person', 'tmdb:771', role='actor')).status_code, 200)
            self.assertEqual((await self.request('person', 'tmdb:771', role='actor')).status_code, 200)
            fetch.assert_awaited_once()

        statements = []

        def observe(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', observe)
        try:
            mounted = await self.request('person', 'tmdb:771', role='actor', category_candidates='true')
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', observe)
        self.assertEqual(mounted.status_code, 200, mounted.text)
        result = mounted.json()
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['category_exclusions'], [99])
        self.assertEqual([row['tmdb_id'] for row in result['works'] if not row.get('category_ids')], [100, 102])
        self.assertEqual([row['tmdb_id'] for row in result['works'] if row.get('category_ids') == [99]], [101])
        self.assertEqual(sum('read_model_documents' in sql for sql in statements), 1)
        self.assertFalse(any('catalogue_credits.role' in sql for sql in statements))

        key = document_key('person', None, 771)
        async with self.Session() as db:
            saved = await read_document(db, key, allow_stale=False)
            works = saved.payload['career']['views']['actor']['works']
            self.assertEqual({row['tmdb_id'] for row in works}, {100, 101, 102})
            self.assertTrue(all('vote_average' not in row['_metadata'] for row in works))
            prefs = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user_id))
            prefs.excluded_categories = []
            await db.commit()
        uncensored = (await self.request('person', 'tmdb:771', role='actor')).json()
        self.assertEqual([row['tmdb_id'] for row in uncensored['works']], [100, 101, 102])
        async with self.Session() as db:
            self.assertEqual((await read_document(db, key, allow_stale=False)).revision, saved.revision)

    async def test_combined_contributor_context_reuses_current_viewer_and_matches_the_route(self):
        from core.security import create_session_token
        from models.users import UserSettings
        from routers.auth import router as auth_router

        await self.login()
        async with self.Session() as db:
            db.add(UserSettings(user_id=self.user_id))
            await db.commit()
        self.app.include_router(auth_router, prefix='/auth')
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.viewer)
        path = f'/auth/page-context/contributor/studio/catalogue:{self.studio_id}'
        params = {'media_type':'movie','source':'local'}
        # Match the mocked standalone key lookup in the combined route too.
        key_override = patch('core.config.settings.tmdb_api_key', None)
        key_override.start()
        self.addCleanup(key_override.stop)
        cold = await self.client.get(path, params={**params, 'defer_cold':True})
        self.assertEqual(cold.json()['contributor'], {'status_code':202, 'data':None})
        self.assertEqual(cold.json()['user']['id'], self.user_id)
        expected = await self.request('studio', f'catalogue:{self.studio_id}', **params,
                                      include_tab_snapshot='true', category_candidates='true')
        first = await self.client.get(path, params={**params, 'defer_cold':True})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.headers['cache-control'], 'private, no-store')
        data = first.json()
        self.assertEqual(data['contributor']['data'], expected.json())
        self.assertTrue(data['viewer_revision'])
        reused = (await self.client.get(path, params={**params,'viewer_revision':data['viewer_revision']})).json()
        self.assertIsNone(reused['profile'])
        self.assertEqual(reused['contributor'], data['contributor'])
        missing = (await self.client.get('/auth/page-context/contributor/studio/catalogue:2147483647')).json()
        self.assertEqual(missing['contributor']['status_code'], 404)
        self.assertEqual(missing['user']['id'], self.user_id)
        denied = await self.client.get(path, headers={'Authorization':'Bearer invalid'})
        self.assertEqual(denied.status_code, 401)

    async def test_combined_context_skips_private_overlay_for_verified_unbound_works(self):
        from core.contributor_availability import movie_job
        from core.security import create_session_token
        from models.connections import MediaServerConnection
        from routers.auth import router as auth_router

        await self.login()
        async with self.Session.begin() as db:
            person = CatalogueEntity(kind='person', name='Remote Actor')
            studio = CatalogueEntity(kind='organization', name='Remote Studio')
            work = CatalogueEntity(kind='series', name='Remote Series', attributes={'first_air_date': '2024-01-01'})
            db.add_all([person, studio, work])
            await db.flush()
            person_id, studio_id = person.id, studio.id
            db.add_all([
                CatalogueIdentity(entity_id=person_id, namespace='tmdb.person', external_id='7703', source='tmdb'),
                CatalogueIdentity(entity_id=studio_id, namespace='tmdb.company', external_id='7704', source='tmdb'),
                CatalogueIdentity(entity_id=work.id, namespace='tmdb.series', external_id='7003', source='tmdb'),
                CatalogueCredit(work_id=work.id, contributor_id=person.id, provider='tmdb', source_key='remote-actor', role='actor'),
                CatalogueCredit(work_id=work.id, contributor_id=studio.id, provider='tmdb', source_key='remote-studio', role='producer'),
                MediaServerConnection(user_id=self.user_id, type='stremio', name='Fixture library', url='', token='fixture'),
            ])
            empty = {'movie': 'empty', 'series': 'empty'}
            for (key, config), payload in (
                (evidence_key('person', 7703, {}, True), {'person_profile': {'id': 7703, 'name': person.name},
                    'screen_works': {'actor': [], 'staff': []}, 'domain_availability': {'actor': empty, 'staff': empty}}),
                (company_profile_key(7704), {'company_profile': {'id': 7704, 'name': studio.name}}),
                (movie_job('studio', 7704), {'domain_availability': {'studio': empty}}),
            ):
                db.add(ContributorEvidence(kind=key[0], native_id=key[1], variant=key[2], config=config,
                    payload={'complete': True, **payload}, expires_at=evidence_now() + timedelta(days=1)))
        self.app.include_router(auth_router, prefix='/auth')
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.viewer)
        paths = (f'person/catalogue:{person_id}', f'studio/catalogue:{studio_id}')
        for path in paths:
            url = f'/auth/page-context/contributor/{path}'
            await self.client.get(url, params={'source': 'local'})
            statements = []
            def capture(conn, cursor, statement, params, context, many):
                if statement.lstrip().startswith(('SELECT', 'WITH')):
                    statements.append(statement)
            event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
            try:
                for scope in ('all', 'in', 'out'):
                    statements.clear()
                    result = await self.client.get(url, params={'source': 'local', 'list_scope': scope})
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(len(statements), 1, (path, scope, [statement[-550:] for statement in statements]))
                    page = result.json()['contributor']['data']
                    self.assertEqual(page['list_count'], 0)
                    self.assertEqual(page['total'], int(scope != 'in'))
                    if scope != 'in':
                        card = page['works'][0]
                        self.assertEqual(card['editor_library'], {'available': True, 'desired': False})
                        self.assertIsNone(card['entry'])
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
        async with self.Session.begin() as db:
            media = Media(title='Local Series', media_type=MediaType.series, tmdb_id=7003)
            db.add(media)
            await db.flush()
            db.add(TrackedEntry(user_id=self.user_id, media_id=media.id, status='watching', notes='Owner note'))
        for path in paths:
            result = await self.client.get(f'/auth/page-context/contributor/{path}',
                                           params={'source': 'local', 'list_scope': 'in'})
            page = result.json()['contributor']['data']
            self.assertEqual(page['list_count'], 1)
            self.assertEqual(page['works'][0]['entry']['notes'], 'Owner note')

    async def test_prepared_tabs_verify_both_contributor_kinds_and_expire_unknown_domains(self):
        from core.contributor_availability import movie_job
        from core.contributor_read_model import remember_company_profile, remember_person_profile

        async with self.Session() as db:
            await remember_person_profile(db, 771, {'id':771,'name':'Fixture person','combined_credits':{'cast':[],'crew':[]}})
            await remember_company_profile(db, 99, {'id':99,'name':'Fixture Studio'})
            studio, config = movie_job('studio', 99)
            job = ContributorEvidence(kind=studio[0],native_id=studio[1],variant=studio[2],config=config,
                expires_at=evidence_now()+timedelta(days=1),payload={'domain_availability':{
                    'studio':{'movie':'empty','series':'empty'}}})
            db.add(job)
            await db.commit()
        person = (await self.request('person', 'tmdb:771', role='actor', include_tab_snapshot='true')).json()
        self.assertTrue(person['tab_availability_current'])
        self.assertEqual(person['tab_roles']['staff']['series'], 'empty')
        studio_url = f'catalogue:{self.studio_id}'
        company = (await self.request('studio', studio_url, include_tab_snapshot='true')).json()
        self.assertTrue(company['tab_availability_current'])
        self.assertEqual(company['tab_domains']['movie'], 'available')
        self.assertEqual(company['tab_domains']['series'], 'empty')
        async with self.Session() as db:
            await db.execute(update(ContributorEvidence).where(ContributorEvidence.kind==studio[0],
                ContributorEvidence.native_id==studio[1],ContributorEvidence.variant==studio[2])
                .values(expires_at=evidence_now()-timedelta(seconds=1)))
            await db.commit()
        expired = (await self.request('studio', studio_url, include_tab_snapshot='true')).json()
        self.assertFalse(expired.get('tab_availability_current'))
        self.assertEqual(expired['tab_domains']['movie'], 'available')
        self.assertEqual(expired['tab_domains']['series'], 'unknown')

    async def test_prepared_tabs_reuse_current_linked_game_absence(self):
        from core.contributor_availability import movie_job
        from core.contributor_read_model import remember_company_profile, remember_person_profile
        from core.game_company_works import JOB as COMPANY_JOB
        from core.game_imdb_person import COMPONENT, CREDIT_POLICY_VERSION, JOB, VERSION
        from models.catalogue import MetadataSnapshot

        await self.login()
        self.viewer.games_access = True
        lifetime = evidence_now() + timedelta(days=1)
        async with self.Session() as db:
            await remember_person_profile(db, 771, {'id':771,'name':'Fixture person','combined_credits':{'cast':[],'crew':[]}})
            await remember_company_profile(db, 99, {'id':99,'name':'Fixture Studio'})
            db.add_all([CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='771', source='tmdb'),
                CatalogueIdentity(entity_id=self.person_id, namespace='imdb.person', external_id='nm0000771', source='imdb'),
                CatalogueIdentity(entity_id=self.studio_id, namespace='igdb.company', external_id='771', source='igdb')])
            studio, config = movie_job('studio', 99)
            db.add(ContributorEvidence(kind=studio[0],native_id=studio[1],variant=studio[2],config=config,
                expires_at=lifetime,payload={'domain_availability':{'studio':{'movie':'empty','series':'empty'}}}))
            db.add_all([MetadataSnapshot(entity_id=self.person_id, provider='imdb', kind=JOB, external_id='nm0000771',
                coverage={'complete':True},expires_at=lifetime),
                MetadataSnapshot(entity_id=self.person_id, provider='imdb', kind=COMPONENT, external_id='nm0000771',
                    coverage={'person_version':VERSION,'source_complete':True,'credit_policy_version':CREDIT_POLICY_VERSION,
                              'role_coverage':{mode:{'source':0,'unmapped':0} for mode in ('actor','staff')}}),
                MetadataSnapshot(entity_id=self.studio_id, provider='igdb', kind=COMPANY_JOB, external_id='771',
                    coverage={'state':'complete','complete':True},expires_at=lifetime)])
            await db.commit()
        person=(await self.request('person', 'tmdb:771', include_tab_snapshot='true')).json()
        self.assertTrue(person['tab_availability_current'],person)
        self.assertEqual(person['tab_roles']['staff']['game'],'empty')
        company=(await self.request('studio', f'catalogue:{self.studio_id}', include_tab_snapshot='true')).json()
        self.assertTrue(company['tab_availability_current'],company)
        self.assertEqual(company['tab_domains']['game'],'empty')
        async with self.Session() as db:
            game=CatalogueEntity(kind='game',name='Stored game',attributes={'game_class':'game'})
            db.add(game)
            await db.flush()
            db.add(CatalogueCredit(work_id=game.id,contributor_id=self.studio_id,provider='igdb',
                source_key='game-studio',role='developer'))
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.kind==COMPANY_JOB,
                MetadataSnapshot.external_id=='771').values(expires_at=evidence_now()-timedelta(seconds=1)))
            await db.commit()
        due=(await self.request('studio', f'catalogue:{self.studio_id}', include_tab_snapshot='true')).json()
        self.assertEqual(due['tab_domains']['game'],'available')
        self.assertFalse(due.get('tab_availability_current'))

    async def test_prepared_studio_credits_follow_group_bindings_and_corrections_offline(self):
        async with self.Session() as db:
            root = CatalogueEntity(kind='organization', name='DC parent')
            member = CatalogueEntity(kind='organization', name='DC member')
            historical = CatalogueEntity(kind='organization', name='Historical studio')
            work = CatalogueEntity(kind='movie', name='Saved film')
            db.add_all([root, member, historical, work])
            await db.flush()
            db.add(CatalogueIdentity(entity_id=root.id, namespace='tmdb.company', external_id='429', source='tmdb'))
            credit = CatalogueCredit(work_id=work.id, contributor_id=member.id, provider='tmdb',
                source_key='studio credit', role='producer')
            db.add(credit)
            await db.commit()
            root_id, member_id, historical_id, work_id, credit_id = (root.id, member.id, historical.id, work.id, credit.id)

        async def titles():
            response = await self.request('studio', 'tmdb:9993', source='local')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['name'], 'DC Entertainment')
            return [row['title'] for row in response.json()['works']]

        self.key_mock.return_value = 'fixture-provider'
        key = DocumentKey('screen_studio', f'{root_id}:429|9993|165407', 'credits', 1)
        with patch('core.tmdb.get_company', AsyncMock(side_effect=RuntimeError('offline'))) as provider:
            self.assertEqual(await titles(), [])
            self.assertEqual(await titles(), [])
            provider.assert_awaited_once()
            async with self.Session() as db:
                first = await read_document(db, key, allow_stale=False)
                self.assertEqual(first.payload['works'], [])
                self.assertEqual(first.payload['contributor_ids'], [root_id])
                self.assertEqual(first.payload['career']['views']['studio']['works'], [])
                identity = CatalogueIdentity(entity_id=member_id, namespace='tmdb.company', external_id='9993', source='tmdb')
                db.add(identity)
                await db.commit()
                identity_id = identity.id
                # The group identity dependency invalidates even without a credit edit.
                self.assertIsNone(await read_document(db, key, allow_stale=False))
            self.assertEqual(await titles(), ['Saved film'])

            statements = []

            def observe(_conn, _cursor, statement, _params, _context, _many):
                statements.append(statement)

            event.listen(self.engine.sync_engine, 'before_cursor_execute', observe)
            try:
                self.assertEqual(await titles(), ['Saved film'])
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', observe)
            prepared = [statement for statement in statements if 'read_model_documents' in statement]
            self.assertEqual(len(prepared), 1)
            self.assertIn('catalogue_contributor_evidence', prepared[0])
            self.assertEqual([sql for sql in statements if 'catalogue_entities' in sql], prepared)
            self.assertFalse(any('catalogue_credits' in statement for statement in statements))

            async with self.Session() as db:
                (await db.get(CatalogueIdentity, identity_id)).entity_id = historical_id
                await db.commit()
            self.assertEqual(await titles(), [])
            async with self.Session() as db:
                (await db.get(CatalogueEntity, member_id)).canonical_company_id = historical_id
                (await db.get(CatalogueEntity, work_id)).name = 'Corrected film'
                await db.commit()
            self.assertEqual(await titles(), ['Corrected film'])
            async with self.Session() as db:
                (await db.get(CatalogueCredit, credit_id)).contributor_id = root_id
                (await db.get(CatalogueEntity, member_id)).canonical_company_id = None
                await db.commit()
            self.assertEqual(await titles(), ['Corrected film'])
            async with self.Session() as db:
                await db.delete(await db.get(CatalogueCredit, credit_id))
                await db.commit()
            self.assertEqual(await titles(), [])

    async def test_verified_company_profile_survives_outage_and_refreshes_once(self):
        from core.contributor_evidence import company_profile_key, run_batch

        self.key_mock.return_value = 'fixture-provider'
        profile = {'id': 711, 'name': 'Provider-only studio', 'headquarters': 'Burbank', 'description': 'Saved profile'}
        with patch('core.tmdb.get_company', AsyncMock(return_value=profile)) as fetch:
            initial = await self.request('studio', 'tmdb:711', source='local')
            fetch.assert_awaited_once()
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()['description'], 'Saved profile')
        self.assertEqual(initial.json()['source'], 'local')
        self.assertEqual(initial.json()['works'], [])
        self.key_mock.reset_mock()
        with patch('core.tmdb.get_company', AsyncMock(side_effect=RuntimeError('offline'))) as fetch:
            repeat = await self.request('studio', 'tmdb:711', source='local')
            self.assertEqual(repeat.json(), initial.json())
            fetch.assert_not_awaited()
        self.key_mock.assert_not_awaited()

        key, _ = company_profile_key(711)
        async with self.Session() as db:
            row = await db.get(ContributorEvidence, key)
            row.expires_at = evidence_now() - timedelta(seconds=1)
            await db.commit()
        with patch('core.tmdb.get_company', AsyncMock(return_value={**profile, 'description': 'Refreshed profile'})) as fetch:
            due = await asyncio.gather(*(self.request('studio', 'tmdb:711', source='local') for _ in range(3)))
            self.assertTrue(all(result.json() == initial.json() for result in due))
            fetch.assert_not_awaited()
            self.assertEqual(await run_batch(self.Session), 1)
            fetch.assert_awaited_once_with(711, api_key='fixture-provider')
            updated = await self.request('studio', 'tmdb:711', source='local')
            self.assertEqual(updated.json()['description'], 'Refreshed profile')

    async def test_missing_provider_company_does_not_enqueue_profile_retries(self):
        from core.contributor_evidence import company_profile_key

        self.key_mock.return_value = 'fixture-provider'
        request = Request('GET', 'https://example.test/company/711')
        unavailable = HTTPStatusError('Unknown company', request=request, response=Response(404, request=request))
        with patch('core.tmdb.get_company', AsyncMock(side_effect=unavailable)) as fetch:
            result = await self.request('studio', 'tmdb:711')
            self.assertEqual(result.status_code, 404, result.text)
            fetch.assert_awaited_once()
        async with self.Session() as db:
            key, _ = company_profile_key(711)
            self.assertIsNone(await db.get(ContributorEvidence, key))

    async def test_credit_insert_during_alias_move_versions_the_new_career(self):
        async with self.Session() as db:
            old = CatalogueEntity(kind='person', name='Old contributor')
            new = CatalogueEntity(kind='person', name='New contributor')
            alias = CatalogueEntity(kind='person', name='Alias')
            work = CatalogueEntity(kind='movie', name='Concurrent credit')
            db.add_all([old, new, alias, work])
            await db.flush()
            alias.canonical_person_id = old.id
            db.add(CatalogueIdentity(entity_id=new.id, namespace='tmdb.person', external_id='1814', source='tmdb'))
            new_id, alias_id, work_id = new.id, alias.id, work.id
            await db.commit()
        url = f'catalogue:{new_id}'
        self.assertEqual((await self.request(key=url)).json()['works'], [])
        async with self.Session() as reparent, self.Session() as insert:
            (await reparent.get(CatalogueEntity, alias_id)).canonical_person_id = new_id
            await reparent.flush()
            insert.add(CatalogueCredit(work_id=work_id, contributor_id=alias_id, provider='tmdb',
                source_key='concurrent', role='actor'))
            added = asyncio.create_task(insert.flush())
            await asyncio.wait({added}, timeout=.2)
            await reparent.commit()
            await added
            rebuilding = asyncio.create_task(self.request(key=url))
            await asyncio.wait({rebuilding}, timeout=.2)
            await insert.commit()
            self.assertEqual((await rebuilding).status_code, 200)
        current = (await self.request(key=url)).json()
        self.assertEqual([row['title'] for row in current['works']], ['Concurrent credit'])
        for kind, expected in (('book', []), ('movie', ['Concurrent credit'])):
            async with self.Session() as db:
                (await db.get(CatalogueEntity, work_id)).kind = kind
                await db.commit()
            self.assertEqual([row['title'] for row in (await self.request(key=url)).json()['works']], expected)

    async def test_old_evidence_backs_off_one_viewer_without_blocking_another(self):
        await self.login()
        key, config = evidence_key('person', 1813, {}, True)
        async with self.Session() as db:
            other = User(email='contributor-two@example.test', username='contributor-two', api_key='other-fixture')
            db.add(other)
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='1813', source='tmdb'))
            db.add(ContributorEvidence(kind=key[0], native_id=key[1], variant=key[2], config=config,
                expires_at=evidence_now() + timedelta(days=1), payload={'complete': True, 'cast': [], 'crew': []}))
            await db.commit()
        profile = {'id': 1813, 'name': 'Prepared person', 'biography': 'Online biography',
                   'combined_credits': {'cast': [], 'crew': []}}
        self.key_mock.side_effect = lambda _db, user_id: 'first-key' if user_id == self.user_id else 'second-key'
        recovered = False

        async def provider(native, api_key):
            if api_key == 'first-key' or not recovered:
                raise TimeoutError('Credential unavailable')
            return profile

        with patch('core.contributor_details.tmdb.get_person', AsyncMock(side_effect=provider)) as fetch:
            first = (await self.request()).json()
            self.assertEqual(first, (await self.request()).json())
            fetch.assert_awaited_once_with(1813, api_key='first-key')
            async with self.Session() as db:
                await db.execute(update(ContributorEvidence).where(ContributorEvidence.native_id == 1813)
                                 .values(attempts=5, expires_at=evidence_now() + timedelta(hours=6), next_attempt_at=None))
                await db.commit()
            self.viewer = other
            self.assertEqual((await self.request()).status_code, 200)
            async with self.Session() as db:
                scheduled = await db.scalar(select(ContributorEvidence.next_attempt_at).where(ContributorEvidence.native_id == 1813))
                self.assertIsNone(scheduled)
            recovered = True
            second = (await self.request()).json()
            self.assertEqual(second['description'], 'Online biography')
            self.assertIsNone(second['notice'])
            self.assertEqual(fetch.await_count, 3)

    async def test_viewer_state_is_private_and_anonymous_filters_require_login(self):
        self.viewer = None
        async with self.Session() as db:
            settings = await db.get(GlobalSettings, 1)
            settings.enable_logged_out_navigation = False
            await db.commit()
        self.assertEqual((await self.request('person')).status_code, 401)
        async with self.Session() as db:
            settings = await db.get(GlobalSettings, 1)
            settings.enable_logged_out_navigation = True
            await db.commit()
        guest = await self.request('person')
        self.assertEqual(guest.status_code, 200, guest.text)
        self.assertEqual(guest.headers['cache-control'], 'private, no-store')
        self.assertEqual(guest.json()['works'][0]['characters'], ['Fixture Character'])
        self.assertIsNone(guest.json()['works'][0]['entry'])
        self.assertIsNone(guest.json()['list_count'])
        self.assertEqual((await self.request('person', list_scope='in')).status_code, 401)
        self.assertEqual((await self.request('person', status='completed')).status_code, 401)
        self.assertEqual((await self.request('person', media_type='game')).status_code, 403)
        await self.login()
        response = await self.request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        row = response.json()['works'][0]
        self.assertEqual(row['characters'], ['Fixture Character'])
        self.assertEqual(row['entry']['status'], 'completed')
        self.assertEqual(response.json()['list_count'], 1)
        data = (await self.request(list_scope='in', status='completed')).json()
        self.assertEqual(data['list_count'], 1)
        self.assertEqual(data['works'][0]['score'], 8)
        self.assertEqual(data['works'][0]['entry']['status'], 'completed')
        self.assertEqual(data['works'][0]['entry']['manual_score'], 8)
        async with self.Session() as db:
            other = User(email='other@example.test', username='other-contributor', api_key='other-fixture')
            db.add(other); await db.commit()
            self.viewer = other
        other_data = (await self.request()).json()
        self.assertEqual(other_data['list_count'], 0)
        self.assertIsNone(other_data['works'][0]['entry'])

    async def test_complete_credit_set_filtered_before_pagination_and_no_import_on_read(self):
        async with self.Session() as db:
            for i in range(30):
                work = CatalogueEntity(kind='series', name=f'Series {i}', attributes={'first_air_date': f'{2021 + i // 12}-{i % 12 + 1:02d}-01'})
                db.add(work); await db.flush()
                db.add(CatalogueIdentity(entity_id=work.id, namespace='tmdb.series', external_id=str(1000+i), source='tmdb'))
                db.add(CatalogueCredit(work_id=work.id, contributor_id=self.person_id, provider='tmdb', source_key=f'cast-{i}', role='actor', character_label='Role'))
            await db.commit()
            before = await db.scalar(select(func.count()).select_from(Media))
        first = (await self.request()).json()
        second = (await self.request(page=2)).json()
        rows = first['works'] + second['works']
        self.assertEqual((first['total'], len(first['works']), len(rows)), (31, 24, 31))
        self.assertFalse(second['has_more'])
        self.assertEqual(len({row['key'] for row in rows}), 31)
        dates = [row['release_date'] or '' for row in rows]
        self.assertEqual(dates, sorted(dates, reverse=True))
        await self.login()
        own = (await self.request(list_scope='in')).json()
        self.assertEqual(len(own['works']), 1)
        movies = (await self.request(media_type='movie')).json()
        self.assertEqual(len(movies['works']), 1)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Media)), before)

    async def test_provider_only_list_membership_counts_beyond_the_editor_window(self):
        await self.login()
        self.key_mock.return_value = 'fixture-key'
        async with self.Session() as db:
            db.add_all([Media(media_type=MediaType.movie, tmdb_id=1100 + i, title=f'Work {i}') for i in range(25)])
            await db.flush()
            old = await db.scalar(select(Media.id).where(Media.tmdb_id == 1100, Media.media_type == MediaType.movie))
            db.add(TrackedEntry(user_id=self.user_id, media_id=old, status='planning', notes='Private note'))
            await db.commit()
        profile = {'id': 713, 'name': 'Provider-only person', 'combined_credits': {'cast': [
            {'id': 1100 + i, 'media_type': 'movie', 'title': f'Work {i}', 'release_date': f'{1980 + i}-01-01'}
            for i in range(25)], 'crew': []}}
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value=profile)):
            first = (await self.request(key='tmdb:713')).json()
            selected = (await self.request(key='tmdb:713', list_scope='in', status='planning')).json()
            excluded = (await self.request(key='tmdb:713', list_scope='out')).json()
        self.assertEqual((first['list_count'], first['total'], len(first['works'])), (1, 25, 24))
        self.assertNotIn(old, {row['id'] for row in first['works']})
        self.assertEqual([(row['id'], row['entry']['notes']) for row in selected['works']], [(old, 'Private note')])
        self.assertEqual((excluded['list_count'], excluded['total'], excluded['has_more']), (1, 24, False))

    async def test_contributor_editor_window_reads_private_state_in_one_statement(self):
        from sqlalchemy import JSON
        from models import Collection, CollectionFile, MediaServerConnection
        from models.base import CollectionSource
        from models.streaming_library import StreamingLibraryIntent
        from models.tracking import MediaFavorite

        await self.login()
        self.key_mock.return_value = 'fixture-key'
        async with self.Session() as db:
            media = Media(media_type=MediaType.movie, tmdb_id=2100, title='Fixture title',
                          tmdb_data={'external_ids': {'imdb_id': 'tt2100'}, 'overview': 'Large provider metadata'})
            connection = MediaServerConnection(user_id=self.user_id, type='stremio', name='Test library', url='', token='fixture')
            db.add_all([media, connection, Media(media_type=MediaType.movie, tmdb_id=2102,
                                               title='No cached metadata', tmdb_data=JSON.NULL)])
            await db.flush()
            collection = Collection(user_id=self.user_id, media_id=media.id)
            db.add_all([collection, MediaFavorite(user_id=self.user_id, media_id=media.id),
                        TrackedEntry(user_id=self.user_id, media_id=media.id, status='completed', notes='My note'),
                        StreamingLibraryIntent(user_id=self.user_id, media_id=media.id, desired=False)])
            await db.flush()
            db.add(CollectionFile(collection_id=collection.id, connection_id=connection.id, source=CollectionSource.stremio))
            await db.commit()
        profile = {'id': 714, 'name': 'Provider-only contributor', 'combined_credits': {'cast': [
            {'id': 2100, 'media_type': 'movie', 'title': 'Saved work'},
            {'id': 2101, 'media_type': 'movie', 'title': 'Provider-only work'},
            {'id': 2102, 'media_type': 'movie', 'title': 'Work without cached metadata'},
        ], 'crew': []}}
        statements = []

        def observe(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', observe)
        try:
            with patch('core.tmdb.get_person', AsyncMock(return_value=profile)):
                response = await self.request(key='tmdb:714')
            self.assertEqual(response.status_code, 200, response.text)
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', observe)
        rows = {row['tmdb_id']: row for row in response.json()['works']}
        self.assertTrue(rows[2100]['entry']['favorite'])
        self.assertEqual(rows[2100]['entry']['notes'], 'My note')
        self.assertEqual(rows[2100]['backdrop'], 'https://images.metahub.space/background/high/tt2100/img')
        self.assertIsNone(rows[2101]['entry'])
        self.assertIsNotNone(rows[2102]['id'])
        self.assertIsNone(rows[2102]['backdrop'])
        for row in rows.values():
            self.assertEqual(row['editor_library'], {'available': True, 'desired': False})
        # A miss includes the conditional warm overlay in the initial document
        # probe. Only the subsequent window query can supply private state.
        overlay = [statement for statement in statements if 'read_model_documents' not in statement
                   and ('media_favorites' in statement or 'streaming_library_intents' in statement)]
        self.assertEqual(len(overlay), 1)
        self.assertIn('collection_files', overlay[0])
        self.assertIn('screen_works_membership', overlay[0])
        self.assertNotIn(', media.tmdb_data,', overlay[0])
        async with self.Session() as db:
            key, _ = evidence_key('person', 714, {}, True)
            saved = (await db.get(ContributorEvidence, key)).payload['screen_works']
            self.assertEqual([row['tmdb_id'] for row in saved['actor']], [2100, 2101, 2102])
            self.assertEqual(saved['staff'], [])
            self.assertNotIn('My note', str(saved))

    async def test_actor_season_order_is_frozen_across_pages(self):
        from models.screen_appearances import ScreenActorAppearance
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='7710', source='tmdb'))
            for number in range(25):
                work = CatalogueEntity(kind='series', name=f'Series {number}', attributes={'release_date': f'{1950 + number}-01-01'})
                db.add(work)
                await db.flush()
                db.add(CatalogueIdentity(entity_id=work.id, namespace='tmdb.series', external_id=str(7720 + number), source='tmdb'))
                db.add(CatalogueCredit(work_id=work.id, contributor_id=self.person_id, provider='tmdb',
                                       source_key='series', role='actor', character_label='Legacy'))
            db.add(ScreenActorAppearance(person_id=7710, series_id=7721, projection={
                'poster': '/first-season.jpg', 'seasons': [
                    {'label':'New Cast','date':'2021-01-03','roles':['Lead'],'role_keys':['lead']},
                    {'label':'Season 3','date':'2023-02-01','roles':['Lead','Guest']},
                ],
            }))
            await db.commit()
        with patch('core.tmdb.get_person', AsyncMock(side_effect=AssertionError('Actor page used a provider'))) as provider:
            first = (await self.request(media_type='series')).json()
            anchor = first['works'][0]
            self.assertEqual((anchor['tmdb_id'], anchor['title'], anchor['release_date'], anchor['characters']),
                             (7721, 'Series 1', '2021-01-03', ['Lead']))
            self.assertEqual(anchor['appearance']['seasons'][1]['roles'], ['Guest'])
            self.assertTrue(anchor['appearance']['poster'].endswith('/first-season.jpg'))
            async with self.Session() as db:
                db.add(ScreenActorAppearance(person_id=7710, series_id=7720, projection={
                    'poster':None, 'seasons':[{'label':'Season 4','date':'2025-01-01','roles':[],'role_keys':[]}],
                }))
                await db.commit()
            second = (await self.request(media_type='series', page=2, cursor=first['next_cursor'])).json()
            self.assertEqual([(r['tmdb_id'], r['release_date']) for r in second['works']], [(7720, '1950-01-01')])
            self.assertNotIn('appearance', second['works'][0])
            fresh = (await self.request(media_type='series')).json()
            self.assertEqual(fresh['works'][0]['tmdb_id'], 7720)
            self.assertEqual(fresh['works'][0]['release_date'], '2025-01-01')
            provider.assert_not_awaited()

    async def test_actor_and_crew_exclude_category_evidence_from_either_source(self):
        from models.catalogue import MetadataSnapshot

        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id, namespace='tmdb.person', external_id='7750', source='tmdb'))
            for native, genres in [(7751, [{'id':23,'name':'Talk Show'}]), (7752, []), (7753, [{'id':36,'name':'History'}]),
                                   (7754, [{'id':18,'name':'Drama'}]), (7755, [])]:
                work = CatalogueEntity(kind='series', name=f'Show {native}', attributes={'genre_ids':[], 'genres':genres})
                db.add(work)
                await db.flush()
                db.add(CatalogueIdentity(entity_id=work.id, namespace='tmdb.series', external_id=str(native), source='tmdb'))
                db.add_all(CatalogueCredit(work_id=work.id, contributor_id=self.person_id, provider='tmdb',
                    source_key=role, role=role) for role in ('actor','director'))
                if native == 7754:
                    db.add(MetadataSnapshot(provider='tvdb', kind='series', external_id='47754', entity_id=work.id,
                                            payload={'genres':[{'id':23,'name':'Talk Show'}]}))
                if native == 7755:
                    db.add(MetadataSnapshot(provider='tvdb', kind='series', external_id='47755', entity_id=work.id,
                                            payload={'genres':[{'id':36,'name':'Awards Show','slug':'awards-show'}]}))
            await db.commit()
        self.result_policy.stop()
        self.key_mock.return_value = 'fixture'
        raw = [{'id':native,'name':f'Show {native}','media_type':'tv','genre_ids':genres}
               for native, genres in [(7751, []),(7752,[10767]),(7753,[36]),(7754,[18]),(7755,[35])]]
        profile = {'id':7750,'name':'Contributor','combined_credits':{
            'cast':raw,'crew':[dict(row,job='Director') for row in raw],
        }}
        with patch('core.tmdb.get_person', AsyncMock(return_value=profile)):
            for kind in ('actor','staff'):
                data = (await self.request(kind, media_type='series')).json()
                self.assertEqual([r['tmdb_id'] for r in data['works']], [7753])
                self.assertEqual(data['total'], 1)

    async def test_season_cast_backfill_resumes_missing_batch_and_saves_public_projection(self):
        from contextlib import asynccontextmanager
        from datetime import datetime, timedelta, timezone
        import httpx
        from core.catalogue_providers import CatalogueProviders, ProviderHTTP
        from core.screen_appearance_backfill import KIND, backfill_screen_appearances
        from models.catalogue import MetadataSnapshot
        from models.screen_appearances import ScreenActorAppearance

        @asynccontextmanager
        async def lane(_provider):
            yield

        native = 7760
        seasons = [
            {'id':number + 50,'season_number':number,'episode_count':6,'air_date':f'202{number}-01-01',
             'name':f'Season {number}','poster_path':f'/season-{number}.jpg'}
            for number in (1,2,3)
        ]

        def response(*numbers):
            return {'id':native,'status':'Ended','seasons':seasons, **{
                f'season/{number}/aggregate_credits':{'cast':[
                    {'id':7710,'roles':[{'character':'Lead'}]} if number == 1 else
                    {'id':7711,'roles':[{'character':'Guest' if number == 2 else 'Host'}]},
                    {'id':7712,'roles':[{'character':'Regular'}]},
                ]}
                for number in numbers
            }}

        requests = []

        def transport(request):
            numbers = [int(resource.split('/')[1]) for resource in request.url.params['append_to_response'].split(',')]
            requests.append(numbers)
            if len(requests) == 2:
                return httpx.Response(429, headers={'Retry-After':'60'})
            return httpx.Response(200, json=response(*numbers))

        async with self.Session() as db, httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            db.add(Media(media_type='series', title='Fixture series', tmdb_id=native))
            await db.commit()
            http = ProviderHTTP(client)
            providers = CatalogueProviders(http, tmdb_key='fixture')
            with patch.object(http, 'lane', lane), patch.object(http,'defer',AsyncMock()) as defer:
                result = await backfill_screen_appearances(db, providers, limit=10)
                self.assertEqual((result['published'],result['deferred']), (0,1))
                defer.assert_awaited_once_with('tmdb', 60)
                self.assertEqual(await db.scalar(select(func.count()).select_from(ScreenActorAppearance)), 0)
                snapshot = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind == KIND))
                self.assertEqual(list(snapshot.payload['pending']['cast']), ['1'])
                snapshot.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
                await db.commit()
                result = await backfill_screen_appearances(db, providers, limit=10)
                self.assertEqual((result['published'], result['cards_changed']), (1,2))
                self.assertEqual(requests, [[1],[2,3],[2,3]])
                last = await backfill_screen_appearances(db, providers, limit=10)
                self.assertEqual(last['examined'], 0)
                self.assertEqual(len(requests), 3)
                saved = {row.person_id: row.projection for row in await db.scalars(select(ScreenActorAppearance))}
                self.assertEqual(saved[7710]['seasons'][0]['label'], 'Season 1')
                self.assertEqual([s['roles'] for s in saved[7711]['seasons']], [['Guest'],['Host']])
                self.assertNotIn(7712, saved)

    async def test_roles_and_characters_merge_but_staff_excludes_cast(self):
        async with self.Session() as db:
            work_id = await db.scalar(select(CatalogueEntity.id).where(CatalogueEntity.kind == 'movie'))
            db.add_all([
                CatalogueCredit(work_id=work_id, contributor_id=self.person_id, provider='tmdb', source_key='second-character', role='actor', character_label='Second Character'),
                CatalogueCredit(work_id=work_id, contributor_id=self.person_id, provider='tmdb', source_key='director', role='director'),
                CatalogueCredit(work_id=work_id, contributor_id=self.person_id, provider='tmdb', source_key='writer', role='writer'),
            ])
            await db.commit()
        actor = (await self.request()).json()['works']
        staff = (await self.request('staff')).json()['works']
        self.assertEqual(len(actor), 1)
        self.assertEqual(set(actor[0]['characters']), {'Fixture Character', 'Second Character'})
        self.assertEqual(set(staff[0]['roles']), {'Director', 'Writer'})
        self.assertEqual(staff[0]['characters'], [])
        self.assertEqual((await self.request('studio', f'catalogue:{self.network_id}')).status_code, 404)
        self.assertEqual((await self.request('actor', f'catalogue:{self.studio_id}')).status_code, 404)
        for key in ('tmdb:0', 'tmdb:9999999999', 'catalogue:-2'):
            self.assertEqual((await self.request(key=key)).status_code, 422)

    async def test_saved_adult_and_disabled_anime_works_are_hidden(self):
        async with self.Session() as db:
            settings = await db.get(GlobalSettings, 1)
            settings.show_anime = False
            for name, attrs in [('Adult', {'adult': True}), ('Anime', {'genres':[{'name':'Animation'}], 'original_language':'ja'})]:
                work = CatalogueEntity(kind='movie', name=name, attributes=attrs)
                db.add(work); await db.flush()
                db.add(CatalogueCredit(work_id=work.id, contributor_id=self.person_id, provider='tmdb', source_key=name, role='actor'))
            await db.commit()
        data = (await self.request()).json()
        self.assertEqual([w['title'] for w in data['works']], ['Fixture movie'])

    async def test_studio_logo_backfill_is_cached_and_preserves_protected_artwork(self):
        from core.studio_artwork import backfill_studio_artwork
        logo = {'id':99,'logos':[{'file_path':'/banner.png','width':1200,'height':400}]}
        with patch('core.studio_artwork.tmdb.get_company_images', AsyncMock(return_value=logo)) as fetch:
            async with self.Session() as db:
                self.assertEqual((await backfill_studio_artwork(db,'fixture'))['updated'],1)
                self.assertEqual((await backfill_studio_artwork(db,'fixture'))['examined'],0)
                fetch.assert_awaited_once()
                studio = await db.get(CatalogueEntity,self.studio_id)
                self.assertEqual(studio.image_url,'https://example.test/logo.png')
                studio.protected_fields = ['attributes.studio_banner']
                await db.commit()
                fetch.return_value = {'id':99,'logos':[{'file_path':'/new.png','width':1200,'height':400}]}
                self.assertEqual((await backfill_studio_artwork(db,'fixture',force=True))['protected'],1)
                self.assertEqual(studio.attributes['studio_banner'],'https://image.tmdb.org/t/p/original/banner.png')
        data = (await self.request('studio',f'catalogue:{self.studio_id}')).json()
        self.assertEqual(data['banner'],'https://image.tmdb.org/t/p/original/banner.png')
        self.assertIsNone((await self.request()).json()['banner'])

    async def test_studio_logo_mismatch_retains_last_good_image_and_bounds_retries(self):
        from core.studio_artwork import backfill_studio_artwork
        async with self.Session() as db:
            studio = await db.get(CatalogueEntity,self.studio_id)
            studio.attributes = {'studio_banner':'https://example.test/saved.png'}
            await db.commit()
            with patch('core.studio_artwork.tmdb.get_company_images', AsyncMock(return_value={'id':100,'logos':[]})) as fetch:
                result = await backfill_studio_artwork(db,'fixture')
                self.assertEqual(result['failed'],1)
                self.assertEqual(studio.attributes['studio_banner'],'https://example.test/saved.png')
                self.assertTrue(studio.attributes['studio_artwork_attempted_at'])
                self.assertNotIn('studio_artwork_checked_at',studio.attributes)
                self.assertNotIn('studio_artwork_version',studio.attributes)
                self.assertEqual((await backfill_studio_artwork(db,'fixture'))['examined'],0)
                fetch.assert_awaited_once()
                self.assertEqual((await backfill_studio_artwork(db,'fixture',force=True))['failed'],1)
                self.assertEqual(fetch.await_count,2)
                self.assertEqual(studio.attributes['studio_banner'],'https://example.test/saved.png')

    async def test_profile_backfill_only_fills_missing_fields_and_resumes_without_refetching(self):
        from core.contributor_backfill import backfill_contributors
        async with self.Session() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            person.attributes = {'birthday':'', 'place_of_birth':'My edit'}
            person.protected_fields = ['attributes.birthday']
            db.add(CatalogueIdentity(entity_id=person.id, namespace='tmdb.person', external_id='77', source='tmdb'))
            await db.commit()
        with patch('core.contributor_backfill.tmdb.get_person_profile', AsyncMock(return_value={'id':77,'biography':'Saved biography','birthday':'1970-01-01','place_of_birth':'Provider location','homepage':'javascript:bad'})) as people, \
             patch('core.contributor_backfill.tmdb.get_company', AsyncMock(return_value={'id':99,'description':'Studio biography','headquarters':'HQ'})) as companies, \
             patch('core.contributor_backfill.tmdb.get_company_aliases', AsyncMock(return_value={'id':99,'results':[{'name':'Studio Alias'}]})):
            async with self.Session() as db:
                first = await backfill_contributors(db, 'fixture')
                person = await db.get(CatalogueEntity, self.person_id)
                self.assertEqual(person.description, 'Saved biography')
                self.assertEqual(person.attributes['birthday'], '')
                self.assertEqual(person.attributes['place_of_birth'], 'My edit')
                self.assertEqual((await db.get(CatalogueEntity,self.studio_id)).attributes['also_known_as'],['Studio Alias'])
                self.assertNotIn('homepage', person.attributes)
                self.assertEqual(first['examined'], 2)
                self.assertEqual((await backfill_contributors(db, 'fixture'))['examined'], 0)
                people.assert_awaited_once(); companies.assert_awaited_once()
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(side_effect=RuntimeError('offline'))):
            self.assertEqual((await self.request()).json()['description'], 'Saved biography')

    async def test_tvdb_profile_backfill_uses_verified_id_and_preserves_tmdb_fields(self):
        from core.contributor_backfill import backfill_contributors
        async with self.Session() as db:
            person = await db.get(CatalogueEntity, self.person_id)
            person.attributes = {'birthday':'1970-01-01'}
            db.add(CatalogueIdentity(entity_id=person.id, namespace='tvdb.person', external_id='77', source='tvdb'))
            await db.commit()
        raw = {'id':77,'birth':'1980-01-01','death':'unknown','birthPlace':'Berlin',
               'biographies':[{'language':'fra','biography':'French'},{'language':'eng','biography':'English biography'}],
               'aliases':[{'name':'Alias'}],'image':'/person/profile.jpg'}
        with patch('core.contributor_backfill.tvdb.get_person', AsyncMock(return_value=raw)):
            async with self.Session() as db:
                result = await backfill_contributors(db,'fixture',provider='tvdb')
                self.assertEqual(result['updated'],1)
                person = await db.get(CatalogueEntity,self.person_id)
                self.assertEqual(person.description,'English biography')
                self.assertEqual(person.attributes['birthday'],'1970-01-01')
                self.assertEqual(person.attributes['place_of_birth'],'Berlin')
                self.assertNotIn('deathday',person.attributes)

    async def test_online_fields_replace_empty_cache_but_preserve_protected_empty_edits(self):
        self.key_mock.return_value = 'fixture'
        async with self.Session() as db:
            person = await db.get(CatalogueEntity,self.person_id)
            person.attributes = {'birthday':''}
            person.protected_fields = ['description','image_url']
            db.add(CatalogueIdentity(entity_id=person.id,namespace='tmdb.person',external_id='77',source='tmdb'))
            await db.commit()
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value={'id':77,'birthday':'1970-01-01','biography':'Online biography','profile_path':'/profile.jpg'})):
            data = (await self.request()).json()
            self.assertEqual(data['birthday'],'1970-01-01')
            self.assertIsNone(data['description'])
            self.assertIsNone(data['image'])

    async def test_provider_metadata_identity_and_same_number_movie_series_remain_distinct(self):
        self.key_mock.return_value = 'fixture'
        profile = {'id': 77, 'name': 'Real Person', 'birthday': '1970-01-01', 'biography': 'Biography.',
                   'homepage': 'javascript:alert(1)', 'imdb_id': 'nm77', 'also_known_as': ['Alias'],
                   'combined_credits': {'cast': [
                       {'id': 55, 'media_type': 'movie', 'title': 'Film', 'character': 'One', 'release_date': '2026-01-01'},
                       {'id': 55, 'media_type': 'movie', 'title': 'Film', 'character': 'Two', 'release_date': '2026-01-01'},
                       {'id': 55, 'media_type': 'tv', 'name': 'Series', 'character': 'Three', 'first_air_date': '2025-01-01'},
                       {'id': 56, 'media_type': 'movie', 'title': 'Adult', 'adult': True},
                   ], 'crew': [{'id': 55, 'media_type': 'movie', 'title': 'Film', 'job': 'Director'},
                               {'id': 57, 'media_type': 'movie', 'title': 'Cast only', 'job': 'Actor'}]}}
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value=profile)):
            data = (await self.request(key='tmdb:77')).json()
            self.assertEqual((data['name'], data['birthday'], data['description']), ('Real Person', '1970-01-01', 'Biography.'))
            self.assertEqual(len(data['works']), 2)
            self.assertEqual(set(data['works'][0]['characters']), {'One','Two'})
            self.assertNotIn('Official website', [link['label'] for link in data['links']])
            self.assertEqual((await self.request('staff', 'tmdb:77')).json()['works'][0]['roles'], ['Director'])
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value={**profile, 'id': 88})) as fetch:
            cached=await self.request(key='tmdb:77')
            self.assertEqual(cached.status_code,200)
            self.assertEqual(cached.json()['name'],'Real Person')
            self.assertEqual(cached.json()['works'], data['works'])
            fetch.assert_not_awaited()
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value=profile)):
            self.assertEqual((await self.request(key='tmdb:88')).status_code,404)
        async with self.Session() as db:
            self.assertIsNone(await db.scalar(select(CatalogueIdentity).where(
                CatalogueIdentity.namespace=='tmdb.person',CatalogueIdentity.external_id=='88')))

    async def test_studio_cursor_keeps_interleaved_sources_in_date_order(self):
        self.key_mock.return_value = 'fixture'
        self.result_policy.stop()
        async with self.Session() as db:
            from models.catalogue import MetadataSnapshot

            awards = CatalogueEntity(kind='series', name='Awards ceremony')
            db.add(awards)
            await db.flush()
            db.add_all([CatalogueIdentity(entity_id=awards.id, namespace='tmdb.series', external_id='2000', source='tmdb'),
                        MetadataSnapshot(entity_id=awards.id, provider='tvdb', kind='series', external_id='12000',
                                         payload={'genres': [{'id': 36, 'name': 'Awards Show'}]})])
            await db.commit()
        movie_rows = [{'id': i+2000, 'title': f'Movie {i}', 'release_date': f'{2050-i}-02-01'} for i in range(30)]
        series_rows = [{'id': i+2000, 'name': f'Series {i}', 'first_air_date': f'{2050-i}-01-01'} for i in range(30)]

        async def movies(**kwargs):
            self.assertEqual(kwargs['sort_by'], 'primary_release_date.desc')
            page = kwargs['page']; return {'results': movie_rows[(page-1)*20:page*20], 'total_pages': 2}

        async def shows(**kwargs):
            self.assertEqual(kwargs['sort_by'], 'first_air_date.desc')
            page = kwargs['page']; return {'results': series_rows[(page-1)*20:page*20], 'total_pages': 2}

        with patch('core.contributor_details.tmdb.get_company', AsyncMock(return_value={'id':99,'name':'Online Studio','headquarters':'HQ'})), \
             patch('core.contributor_details.tmdb.discover_movies', AsyncMock(side_effect=movies)) as movie_mock, \
             patch('core.contributor_details.tmdb.discover_shows', AsyncMock(side_effect=shows)) as show_mock:
            data = (await self.request('studio', f'catalogue:{self.studio_id}')).json()
            self.assertEqual(data['name'], 'Fixture Studio')
            self.assertEqual(data['headquarters'], 'HQ')
            opening = data
            all_rows = list(data['works'])
            page = 1
            while data['has_more']:
                page += 1
                response = await self.request('studio', f'catalogue:{self.studio_id}', page=page, cursor=data['next_cursor'], source='provider')
                self.assertEqual(response.status_code, 200)
                data = response.json(); all_rows += data['works']
                self.assertLess(page, 5)
            self.assertEqual(len(all_rows), 60)
            self.assertEqual(len({row['key'] for row in all_rows}), 60)
            self.assertNotIn('series:2000', {row['key'] for row in all_rows})
            self.assertIn('movie:2000', {row['key'] for row in all_rows})
            dates = [row['release_date'] or '' for row in all_rows]
            self.assertEqual(dates, sorted(dates, reverse=True))
            movie_mock.reset_mock()
            show_mock.reset_mock()
            self.key_mock.reset_mock()
            self.key_mock.return_value = None
            warm = (await self.request('studio', f'catalogue:{self.studio_id}')).json()
            self.assertEqual(warm, opening)
            warm_rows = list(warm['works'])
            for page in range(2, 4):
                reply = await self.request('studio', f'catalogue:{self.studio_id}', page=page,
                                           cursor=warm['next_cursor'], source='provider')
                self.assertEqual(reply.status_code, 200)
                warm = reply.json()
                warm_rows.extend(warm['works'])
            self.assertFalse(warm['has_more'])
            self.assertEqual(warm_rows, all_rows)
            movie_mock.assert_not_called()
            show_mock.assert_not_called()
            self.key_mock.assert_not_called()
            from core import contributor_details
            self.key_mock.return_value = 'fixture'
            async def fail_refresh(**kwargs):
                raise RuntimeError('Provider offline')

            movie_mock.side_effect = fail_refresh
            show_mock.side_effect = fail_refresh
            future = contributor_details.time() + contributor_details.STUDIO_PAGE_TTL + 1
            with patch.object(contributor_details, 'time', return_value=future):
                stale = (await self.request('studio', f'catalogue:{self.studio_id}')).json()
                self.assertEqual(stale, opening)
                refreshes = list(contributor_details._studio_refreshes.values())
                if refreshes:
                    await asyncio.gather(*refreshes)
                movie_mock.assert_awaited_once()
                show_mock.assert_awaited_once()
                self.key_mock.reset_mock()
                self.assertEqual((await self.request('studio', f'catalogue:{self.studio_id}')).json(), opening)
                self.key_mock.assert_not_called()
            await self.login()
            movie_mock.reset_mock()
            show_mock.reset_mock()
            path = f'catalogue:{self.studio_id}'
            async with self.Session() as db:
                cached_movie = Media(media_type=MediaType.movie, tmdb_id=2000, title='Movie 0')
                db.add(cached_movie)
                await db.flush()
                db.add(TrackedEntry(user_id=self.user_id, media_id=cached_movie.id, status='watching', notes='Visible editor state'))
                latest_awards = CatalogueEntity(kind='series', name='Later category correction')
                db.add(latest_awards)
                await db.flush()
                db.add_all([CatalogueIdentity(entity_id=latest_awards.id, namespace='tmdb.series', external_id='2001', source='tmdb'),
                            MetadataSnapshot(entity_id=latest_awards.id, provider='tvdb', kind='series', external_id='12001',
                                             payload={'genres': [{'id': 36, 'name': 'Awards Show'}]})])
                await db.commit()
            signed_in = (await self.request('studio', path)).json()
            self.assertEqual(signed_in['list_count'], 1)  # Only the known local career contributes to this count.
            self.assertNotIn('series:2001', {row['key'] for row in signed_in['works']})
            listed_remote = next(row for row in signed_in['works'] if row['key'] == 'movie:2000')
            self.assertEqual(listed_remote['list_status'], 'watching')
            self.assertEqual(listed_remote['entry']['notes'], 'Visible editor state')
            outside = (await self.request('studio', path, list_scope='out')).json()
            self.assertEqual(outside['list_count'], 1)
            self.assertNotIn('movie:2000', {row['key'] for row in outside['works']})
            own = (await self.request('studio', f'catalogue:{self.studio_id}', list_scope='in')).json()
            self.assertEqual(len(own['works']), 1)
            movie_mock.assert_not_called()
            show_mock.assert_not_called()
            self.assertEqual((await self.request('studio', f'catalogue:{self.studio_id}', cursor='{}')).status_code, 422)

    async def test_studio_failure_keeps_saved_works_and_continuation_returns_retry(self):
        self.key_mock.return_value = 'fixture'
        with patch('core.contributor_details.tmdb.get_company', AsyncMock(side_effect=RuntimeError('private key error'))):
            data = (await self.request('studio', f'catalogue:{self.studio_id}')).json()
            self.assertEqual(len(data['works']), 1)
            self.assertNotIn('private key', data['notice'])
            self.assertEqual((await self.request('studio', f'catalogue:{self.studio_id}', cursor='{}', source='provider')).status_code, 502)

    async def test_game_defer_cold_and_opportunistic_persistence_errors_do_not_break_contributor_pages(self):
        from sqlalchemy.exc import IntegrityError

        self.viewer.games_access = True
        game_cold = await self.request('person', f'catalogue:{self.person_id}', media_type='game', defer_cold=True)
        self.assertEqual(game_cold.status_code, 202)
        studio_game_cold = await self.request('studio', f'catalogue:{self.studio_id}', media_type='game', defer_cold=True)
        self.assertEqual(studio_game_cold.status_code, 202)
        missing_game = await self.request('person', 'catalogue:2147483647', media_type='game', defer_cold=True)
        self.assertEqual(missing_game.status_code, 404)

        self.key_mock.return_value = 'fixture'
        profile = {
            'id': 910001, 'name': 'Cold Person', 'imdb_id': 'nm9100001',
            'known_for_department': 'Acting', 'biography': 'Bio text.',
            'combined_credits': {
                'cast': [{'id': 910101, 'media_type': 'movie', 'title': 'Cold Movie', 'release_date': '2020-01-01', 'character': 'Lead', 'genre_ids': [18]}],
                'crew': [],
            },
        }
        db_err = IntegrityError('stmt', {}, Exception('boom'))
        with patch('core.contributor_details.tmdb.get_person', AsyncMock(return_value=profile)), \
             patch('core.person_identities.verified_tmdb_person', AsyncMock(side_effect=db_err)), \
             patch('core.contributor_read_model.remember_person_profile', AsyncMock(side_effect=db_err)):
            res = await self.request('person', 'tmdb:910001')
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()['name'], 'Cold Person')
        self.assertEqual([w['title'] for w in res.json()['works']], ['Cold Movie'])
