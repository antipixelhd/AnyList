"""Independent shelves and shared preview-to-timeline ownership."""
import asyncio
import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'progressive-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')
from core import browse, chronological_discovery as discovery
from core.release_snapshots import ReleaseSnapshots, FRESH_SECONDS


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory=self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(discovery,'_snapshots',ReleaseSnapshots(lambda:Path(directory))))
        discovery._cache._store.clear()
        self.filters=dict(genres=[],start=None,end=date.today().isoformat(),status='',provider=None,
            region='DE',sort='newest',min_popularity=25)

    async def asyncTearDown(self):
        await discovery.close()

    async def test_default_display_identity_and_publication_guards(self):
        from core import browse_snapshot_cache as cache
        options = dict(media_type='movie', key='fixture', mdblist_key='ranked', region='DE',
                       show_anime=True, min_runtime=30, excluded_genres=[99, 10770], min_score=0)
        timeline = dict(options, sort='newest', end=date.today().isoformat(), page=1)
        key = cache.identity(timeline, timeline=True)
        self.assertIsNotNone(key)
        self.assertEqual(key, cache.identity(dict(timeline, min_score=0.0, excluded_genres=[10770,99]), timeline=True))
        self.assertEqual(key, cache.identity(dict(timeline, end=None), timeline=True))
        self.assertEqual(cache.identity(options), cache.identity(timeline))
        genre_key = cache.identity(dict(timeline, genres=[28, 18]), timeline=True)
        self.assertIsNotNone(genre_key)
        self.assertEqual(genre_key, cache.identity(dict(timeline, genres=[18, 28]), timeline=True))
        self.assertNotEqual(key, genre_key)
        self.assertIsNone(cache.identity(dict(timeline, genres=[18])))
        for changes in (dict(region='FR'), dict(include_rereleases=True), dict(show_anime=False),
                        dict(excluded_genres=[]), dict(media_type='series'), dict(key='other')):
            self.assertNotEqual(key, cache.identity({**timeline, **changes}, timeline=True))
        for changes in (dict(page=2), dict(term='test'), dict(genres=['name:Custom']), dict(cursor=(1,2,3)),
                        dict(end='2000-01-01'), dict(provider=8), dict(audience_curation=False)):
            self.assertIsNone(cache.identity({**timeline, **changes}, timeline=True))
        card = {'title':'Public movie', 'type':'movie'}
        value = dict(results=[card], page=1, source='remote', has_more=True, cursor='next')
        self.assertTrue(cache.valid_payload(value))
        for changes in (dict(incomplete=True), dict(source='local'), dict(notice='unavailable'),
                        dict(cursor=None), dict(results=[dict(card, entry={'notes':'private'})])):
            self.assertFalse(cache.valid_payload({**value, **changes}))

    async def test_six_card_preview_leaves_complete_window_for_timeline_without_duplicate_acquisition(self):
        await self.exercise_shared_preview()

    async def test_timeline_started_first_still_publishes_six_cards_and_persists_preview_owned_selection(self):
        await self.exercise_shared_preview(timeline_first=True)
        self.assertTrue(list(discovery._snapshots.directory().glob('*.json')))

    async def exercise_shared_preview(self, timeline_first=False):
        blocked=asyncio.Event(); entered=asyncio.Event(); acquired=[]
        async def provider(url, **kwargs):
            if '/discover/' in url:
                return {'total_pages':1,'results':[dict(id=i,name=f'Title {i}',popularity=80,
                    first_air_date=date.today().isoformat() if i<=6 else '2020-01-01') for i in range(1,14)]}
            identifier=int(url.rsplit('/',1)[1]);acquired.append(identifier)
            if identifier>6:
                entered.set();await blocked.wait()
            return dict(id=identifier,name=f'Title {identifier}',popularity=80,
                first_air_date=date.today().isoformat() if identifier<=6 else '2020-01-01',
                seasons=[] if identifier<=6 else [{'season_number':2,'air_date':date.today().isoformat()}])
        with patch('core.tmdb._get',AsyncMock(side_effect=provider)):
            full=None
            if timeline_first:
                full=asyncio.create_task(discovery.page('series','fixture',self.filters))
                await entered.wait()
            meta, preview=await asyncio.wait_for(discovery.page('series','fixture',self.filters,size=6,preview=True),1)
            self.assertEqual(len(preview),6)
            self.assertTrue(meta['partial'])
            self.assertTrue(discovery._pending)
            await entered.wait()
            # Explicit route defaults reuse the shelf job, even with no end date.
            if full is None:full=asyncio.create_task(discovery.page('series','fixture',{**self.filters,'end':None,
                'cinema':False,'audience_curation':True,'include_returning':True,'include_rereleases':None,'cinema_country':None}))
            await asyncio.sleep(0)
            self.assertFalse(full.done())
            blocked.set(); _, rows=await full
        self.assertEqual(len(rows),13)
        self.assertEqual(len(acquired),len(set(acquired)))
        self.assertEqual(len([row for row in rows if row.get('release_season')==2]),7)
        self.assertEqual([row['release_event'] for row in rows], sorted([row['release_event'] for row in rows],reverse=True))
        self.assertFalse(discovery._pending)

    async def test_fewer_than_six_results_finishes_without_hanging(self):
        with patch('core.tmdb._get',AsyncMock(return_value={'results':[],'total_pages':1})):
            _, rows=await asyncio.wait_for(discovery.page('series','fixture',self.filters,size=6,preview=True),1)
        self.assertEqual(rows,[])
        self.assertFalse(discovery._pending)

    async def test_preview_overlaps_later_discovery_pages_and_full_pool_keeps_final_summaries(self):
        blocked=asyncio.Event();entered=asyncio.Event();details=[]
        async def provider(url, *, params, cache_ttl, **kwargs):
            self.assertEqual(cache_ttl,2*3600)
            if '/discover/' in url:
                if params['page']>1:
                    entered.set();await blocked.wait()
                identifiers=range(1,7) if params['page']==1 else range(1,13)
                return {'total_pages':2,'results':[dict(id=i,name='First' if params['page']==1 else 'Latest',
                    first_air_date=date.today().isoformat(),popularity=80) for i in identifiers]}
            identifier=int(url.rsplit('/',1)[1]);details.append(identifier)
            return dict(id=identifier,first_air_date=date.today().isoformat(),popularity=80)
        with patch('core.tmdb._get',AsyncMock(side_effect=provider)):
            _,preview=await asyncio.wait_for(discovery.page('series','fixture',self.filters,size=6,preview=True),1)
            await entered.wait();self.assertFalse(blocked.is_set())
            self.assertEqual(len(preview),6)
            full=asyncio.create_task(discovery.page('series','fixture',self.filters))
            await asyncio.sleep(0);self.assertFalse(full.done())
            blocked.set();_,rows=await full
        self.assertEqual(len(rows),12)
        self.assertTrue(all(row['title']=='Latest' for row in rows))
        self.assertEqual(len(details),len(set(details)))

    async def test_snapshot_is_still_fresh_after_three_hours_for_another_provider_key(self):
        import json,time
        with patch('core.tmdb._get',AsyncMock(return_value={'results':[],'total_pages':1})):
            await discovery.page('series','first-key',self.filters,preview=True)
        discovery._cache._store.clear()
        path=next(discovery._snapshots.directory().glob('*.json'));saved=json.loads(path.read_text())
        saved['fetched_at']=time.time()-3*3600;path.write_text(json.dumps(saved))
        with patch('core.tmdb._get',AsyncMock(side_effect=AssertionError('warm public selection refetched'))) as read:
            _,rows=await discovery.page('series','second-key',self.filters)
        self.assertEqual(rows,[]);read.assert_not_awaited()

    async def test_cancelling_a_cold_read_cleans_up_overlapped_discovery(self):
        tails_entered=asyncio.Event();details_entered=asyncio.Event();cancelled=asyncio.Event()
        tail_count=tail_cancels=0
        async def provider(url,*,params,**kwargs):
            nonlocal tail_count,tail_cancels
            if '/discover/' in url and params['page']==1:
                return {'total_pages':2,'results':[dict(id=i,name='Candidate',popularity=80,
                    first_air_date=date.today().isoformat()) for i in range(1,7)]}
            if '/discover/' in url:
                tail_count+=1
                if tail_count==2:tails_entered.set()
                try:await asyncio.Event().wait()
                except asyncio.CancelledError:
                    tail_cancels+=1
                    if tail_cancels==2:cancelled.set()
                    raise
            details_entered.set();await asyncio.Event().wait()
        with patch('core.tmdb._get',AsyncMock(side_effect=provider)):
            request=asyncio.create_task(discovery.page('series','fixture',self.filters))
            await asyncio.wait_for(tails_entered.wait(),1)
            await asyncio.wait_for(details_entered.wait(),1)
            request.cancel();await asyncio.gather(request,return_exceptions=True)
            await asyncio.wait_for(cancelled.wait(),1)
        self.assertFalse(discovery._pending)

    async def test_finished_preview_survives_memory_cache_loss_without_provider_requests(self):
        with patch('core.tmdb._get',AsyncMock(return_value={'results':[],'total_pages':1})):
            await discovery.page('series','fixture',self.filters,preview=True)
        discovery._cache._store.clear()
        with patch('core.tmdb._get',AsyncMock(side_effect=AssertionError('restart reacquired evidence'))) as read:
            _,rows=await discovery.page('series','fixture',self.filters)
        self.assertEqual(rows,[]);read.assert_not_awaited()

    async def test_stale_preview_paints_while_timeline_waits_for_fresh_selection(self):
        import json,time
        from datetime import timedelta
        upper=date.today();lower=upper-timedelta(days=discovery.WINDOW_DAYS-1)
        identity=discovery.selection_identity('series',self.filters,lower.isoformat(),upper.isoformat(),True,'')
        await discovery._snapshots.write(identity,{'rows':[],'partial':False})
        path=discovery._snapshots.path(identity);saved=json.loads(path.read_text())
        saved['fetched_at']=time.time()-FRESH_SECONDS-100;path.write_text(json.dumps(saved))
        entered=asyncio.Event();release=asyncio.Event()
        async def build(*args,**kwargs):
            entered.set();await release.wait();return {'rows':[],'partial':False}
        with patch.object(discovery,'_selection',side_effect=build) as acquire:
            await asyncio.wait_for(discovery.page('series','fixture',self.filters,preview=True),1)
            await entered.wait()
            timeline=asyncio.create_task(discovery.page('series','fixture',self.filters))
            await asyncio.sleep(.01);self.assertFalse(timeline.done())
            release.set();await timeline
            self.assertEqual(acquire.call_count,1)

    async def test_disk_cache_bounds_expiry_and_failed_refresh_preserve_usable_snapshot(self):
        import json,time
        from datetime import timedelta
        from core import release_snapshots
        with patch.object(release_snapshots,'MAX_RECORDS',2):
            for identity in range(3):
                await discovery._snapshots.write(identity,{'rows':[],'partial':False})
        self.assertEqual(len(list(discovery._snapshots.directory().glob('*.json'))),2)
        upper=date.today();lower=upper-timedelta(days=discovery.WINDOW_DAYS-1)
        identity=discovery.selection_identity('series',self.filters,lower.isoformat(),upper.isoformat(),True,'')
        await discovery._snapshots.write(identity,{'rows':[],'partial':False})
        path=discovery._snapshots.path(identity);saved=json.loads(path.read_text())
        saved['fetched_at']=time.time()-FRESH_SECONDS-100;path.write_text(json.dumps(saved))
        original=path.read_bytes()
        with patch.object(discovery,'_selection',AsyncMock(side_effect=RuntimeError('provider down'))):
            _,rows=await discovery.page('series','fixture',self.filters,preview=True)
            self.assertEqual(rows,[])
            await asyncio.gather(*(entry[0] for entry in list(discovery._pending.values())),return_exceptions=True)
            self.assertEqual(path.read_bytes(),original)
            with self.assertRaises(RuntimeError):
                await discovery.page('series','fixture',self.filters)
        saved['fetched_at']=time.time()-release_snapshots.STALE_SECONDS-1;path.write_text(json.dumps(saved))
        self.assertIsNone(await discovery._snapshots.read(identity))

    async def test_stale_preview_remains_available_when_refresh_capacity_is_full(self):
        import json,time
        from datetime import timedelta
        upper=date.today();lower=upper-timedelta(days=discovery.WINDOW_DAYS-1)
        identity=discovery.selection_identity('series',self.filters,lower.isoformat(),upper.isoformat(),True,'')
        await discovery._snapshots.write(identity,{'rows':[],'partial':False})
        path=discovery._snapshots.path(identity);saved=json.loads(path.read_text())
        saved['fetched_at']=time.time()-FRESH_SECONDS-100;path.write_text(json.dumps(saved))
        with patch.object(discovery,'MAX_SELECTIONS',0),patch.object(discovery,'_selection',AsyncMock()) as build:
            _,rows=await discovery.page('series','fixture',self.filters,preview=True)
            self.assertEqual(rows,[]);build.assert_not_awaited()
            with self.assertRaises(discovery.tmdb.TMDBUnavailable):
                await discovery.page('series','fixture',self.filters)

    async def test_ready_shelf_is_delivered_before_slow_newest_and_disconnect_cleans_reads(self):
        blocked=asyncio.Event(); cancelled=asyncio.Event()
        async def remote(term,kind,key,filters,*args,**kwargs):
            if filters['sort']=='newest':
                try:await blocked.wait()
                except asyncio.CancelledError:cancelled.set();raise
            return {},[]
        async def compose(*args,**kwargs):return {'results':[]}
        with patch.object(browse,'remote_page',side_effect=remote), \
             patch.object(browse,'browse_page',side_effect=compose), \
             patch('core.tracking_editor.attach_editor_context',AsyncMock()):
            stream=browse.iter_browse_sections(AsyncMock(),None,media_type='series',region='DE',show_anime=True,key='fixture')
            first=await asyncio.wait_for(anext(stream),1)
            self.assertEqual(first['index'],0)
            await stream.aclose()
        self.assertTrue(cancelled.is_set())


@unittest.skipUnless(os.getenv('STATISTICS_TEST_DATABASE_URL'), 'Requires disposable PostgreSQL')
class BrowseStreamDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_http_client_reuses_completed_public_selection_without_reusing_viewer_state(self):
        import json,httpx
        from core import tmdb
        from test_statistics_pg import StatisticsDatabaseTests
        from models import User,Media
        from models.base import MediaType
        from models.tracking import TrackedEntry
        fixture=StatisticsDatabaseTests(methodName='runTest')
        directory=self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(discovery,'_snapshots',ReleaseSnapshots(lambda:Path(directory))))
        self.enterContext(patch.object(tmdb,'_cache',tmdb._TTLCache()))
        discovery._cache._store.clear()
        await fixture.asyncSetUp()
        try:
            owner=fixture.viewer
            async with fixture.Session() as db:
                movie=await db.get(Media,fixture.media_id)
                movie.tmdb_id=1000;movie.release_date=date.today().isoformat()
                movie.tmdb_data={**movie.tmdb_data,'popularity':80,'vote_count':500}
                series=Media(title='Shared series',media_type=MediaType.series,tmdb_id=1000,
                    release_date=date.today().isoformat(),tmdb_data={'popularity':80,'vote_count':500})
                other=User(username='other-client',email='other-client@example.test',api_key='other-key')
                db.add_all([series,other]);await db.flush()
                db.add(TrackedEntry(user_id=owner.id,media_id=series.id,status='watching',rating_mode='manual',manual_score=7))
                await db.commit()
            raw=dict(id=1000,title='Shared movie',name='Shared series',popularity=80,vote_count=500,
                release_date=date.today().isoformat(),first_air_date=date.today().isoformat(),genre_ids=[18],runtime=100)
            async def provider(client,url,headers,params,retries):
                if '/watch/providers/' in url:
                    return {'results': [{'provider_id': 1, 'provider_name': 'Service'}]}
                if '/discover/' in url:
                    return {'results':[raw],'total_pages':1}
                if '/tv/' in url:
                    return {**raw, 'seasons': [{'season_number':1, 'name':'First Arc',
                                               'air_date':raw['first_air_date']}]}
                return raw
            from core import browse_snapshot_cache as snapshots, screen_browse_cache
            from core.settings_store import ScreenDiscoverySettings
            from core.config import settings
            policy = ScreenDiscoverySettings(True, True, 'DE', None, None, False, 'fixture', 'fixture')
            with patch.object(settings, 'data_dir', Path(directory)), \
                 patch.object(snapshots, '_memory', tmdb._TTLCache(8)), \
                 patch.object(screen_browse_cache, '_pages', tmdb._TTLCache(8)), \
                 patch('core.tmdb._request',AsyncMock(side_effect=provider)) as read, \
                 patch('core.settings_store.screen_discovery_settings', AsyncMock(return_value=policy)), \
                 patch('core.mdblist_discovery.ranked_rows',AsyncMock(return_value=([raw],False))):
                for kind in ('movie','series'):
                    fixture.viewer=owner
                    response=await fixture.client.get('/tracking/browse/sections',params={'media_type':kind,'region':'DE','stream':'true'})
                    updates=[json.loads(line) for line in response.text.splitlines()]
                    self.assertEqual(len(updates),4,response.text)
                    owned=[row for update in updates for row in update['section']['results']]
                    self.assertTrue(any(row['score'] in (7,8) for row in owned))
                    newest = next(update for update in updates if update['index'] == 1)
                    self.assertTrue(newest['timeline']['results'])
                    self.assertEqual(next(u['facets'] for u in updates if 'facets' in u)['providers'][0]['name'], 'Service')
                    calls=read.await_count;self.assertGreater(calls,0)
                    snapshots._memory._store.clear()
                    self.assertTrue(list((Path(directory) / 'browse-snapshots').glob('*.json')))
                    discovery._cache._store.clear()  # Also prove durable, worker-independent reuse.
                    fixture.viewer=other
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture.app),base_url='http://other-client') as client:
                        response=await client.get('/tracking/browse/sections',params={'media_type':kind,'region':'DE','stream':'true'})
                    updates=[json.loads(line) for line in response.text.splitlines()]
                    self.assertEqual(len(updates),4,response.text)
                    self.assertEqual(read.await_count,calls)
                    self.assertTrue(all(not row.get('entry') for update in updates
                                        for row in update.get('timeline', {}).get('results', [])))
                    with patch.object(browse, 'browse_page', side_effect=AssertionError('recomposed page')):
                        timeline = await fixture.client.get('/tracking/browse', params={'media_type':kind,
                            'region':'DE','timeline':'true','sort':'newest','end':date.today().isoformat()})
                        implicit_end = await fixture.client.get('/tracking/browse', params={'media_type':kind,
                            'region':'DE','sort':'newest'})
                        bundled = await fixture.client.get('/tracking/browse', params={'media_type':kind,
                            'region':'DE','timeline':'true','sort':'newest','end':date.today().isoformat(),
                            'with_facets':'true'})
                    self.assertEqual(bundled.json()['facets']['providers'][0]['name'], 'Service')
                    self.assertEqual(bundled.json()['results'], timeline.json()['results'])
                    self.assertEqual(implicit_end.json()['results'], timeline.json()['results'])
                    self.assertEqual(timeline.status_code, 200, timeline.text)
                    self.assertEqual(timeline.json()['cursor'], newest['timeline']['cursor'])
                    self.assertEqual([row['release_event'] for row in timeline.json()['results']],
                                     [row['release_event'] for row in newest['timeline']['results']])
                    # Genre-filtered Timeline caches its own public snapshot without colliding with the unfiltered bundle.
                    genre_cold = await fixture.client.get('/tracking/browse', params={'media_type':kind,
                        'region':'DE','timeline':'true','sort':'newest','genres':'18','with_facets':'true'})
                    self.assertEqual(genre_cold.status_code, 200, genre_cold.text)
                    self.assertTrue(genre_cold.json()['results'])
                    self.assertEqual(genre_cold.json()['facets']['providers'][0]['name'], 'Service')
                    genre_calls = read.await_count
                    with patch.object(browse, 'browse_page', side_effect=AssertionError('recomposed genre timeline')):
                        genre_warm = await fixture.client.get('/tracking/browse', params={'media_type':kind,
                            'region':'DE','timeline':'true','sort':'newest','genres':'18'})
                    self.assertEqual(genre_warm.status_code, 200, genre_warm.text)
                    self.assertEqual(genre_warm.json()['results'], genre_cold.json()['results'])
                    self.assertEqual(read.await_count, genre_calls)
                    rows=[row for update in updates for row in update['section']['results']]
                    self.assertTrue(rows)
                    self.assertTrue(all(row['score'] is None and row['list_status'] is None for row in rows))
                    if kind=='series':
                        ranked=next(update['section']['results'] for update in updates if update['index']==0)
                        self.assertEqual(ranked[0]['series_season'],
                            {'number':1, 'name':'First Arc', 'date':raw['first_air_date']})
        finally:
            await discovery.close()
            await tmdb.close()
            await fixture.asyncTearDown()

    async def test_stream_keeps_private_state_scoped_and_respects_guest_browsing(self):
        import json
        from test_statistics_pg import StatisticsDatabaseTests
        from models import GlobalSettings, Media, User
        fixture=StatisticsDatabaseTests(methodName='runTest')
        await fixture.asyncSetUp()
        try:
            async with fixture.Session() as db:
                media=await db.get(Media,fixture.media_id)
                media.tmdb_data={**media.tmdb_data,'popularity':80,'vote_count':500}
                await db.commit()
            with patch('core.settings_store.get_server_tmdb_key', return_value=None):
                owner=await fixture.client.get('/tracking/browse/sections?stream=true')
                self.assertEqual(owner.status_code,200,owner.text)
                self.assertEqual(owner.headers['cache-control'],'private, no-store')
                self.assertEqual(owner.headers['x-accel-buffering'],'no')
                sections=[json.loads(line) for line in owner.text.splitlines()]
                self.assertEqual({update['index'] for update in sections},set(range(4)))
                owned=[row for update in sections for row in update['section']['results'] if row['id']==fixture.media_id]
                self.assertTrue(owned)
                self.assertTrue(all(row['list_status']=='completed' and row['score']==8 for row in owned))
                async with fixture.Session() as db:
                    other=User(username='other-viewer',email='other@example.test',api_key='other-fixture')
                    db.add(other);await db.commit();fixture.viewer=other
                response=await fixture.client.get('/tracking/browse/sections?stream=true')
                rows=[row for line in response.text.splitlines() for row in json.loads(line)['section']['results']]
                self.assertTrue(all(row['list_status'] is None and row['score'] is None for row in rows))
                fixture.viewer=None
                guest=await fixture.client.get('/tracking/browse/sections?stream=true')
                self.assertEqual(guest.status_code,200,guest.text)
                self.assertEqual(guest.headers['cache-control'],'private, no-store')
                guest_sections=[json.loads(line) for line in guest.text.splitlines()]
                self.assertEqual({update['index'] for update in guest_sections},set(range(4)))
                guest_rows=[row for update in guest_sections for row in update['section']['results']]
                self.assertTrue(guest_rows)
                self.assertTrue(all(row.get('list_status') is None and row.get('score') is None for row in guest_rows))
                async with fixture.Session() as db:
                    settings=await db.get(GlobalSettings,1)
                    settings.enable_logged_out_navigation=False
                    await db.commit()
                self.assertEqual((await fixture.client.get('/tracking/browse/sections?stream=true')).status_code,401)
        finally:
            await fixture.asyncTearDown()

    async def test_local_tmdb_snapshots_hydrate_timeline_seasons_facets_and_oldest_title_browse(self):
        from datetime import datetime, timedelta, timezone
        from core import browse_snapshot_cache as snapshots, tmdb
        from core.browse_series_seasons import attach_ranked_seasons
        from core.config import settings
        from core.settings_store import ScreenDiscoverySettings
        from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
        from test_statistics_pg import StatisticsDatabaseTests

        fixture = StatisticsDatabaseTests(methodName='runTest')
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(discovery, '_snapshots', ReleaseSnapshots(lambda: Path(directory))))
        self.enterContext(patch.object(tmdb, '_cache', tmdb._TTLCache()))
        discovery._cache._store.clear()
        await fixture.asyncSetUp()
        try:
            today = date.today().isoformat()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            future_exp = now + timedelta(days=30)
            expired_exp = now - timedelta(days=1)

            async with fixture.Session() as db:
                # Seed mirrored movie + series snapshots and CatalogueEntity rows for local oldest/title Browse.
                e_old = CatalogueEntity(
                    kind='movie', name='Alpha Classic', image_url='/alpha.jpg',
                    attributes={
                        'release_date': '1979-05-25', 'popularity': 60.0, 'vote_count': 1200,
                        'vote_average': 8.4, 'runtime': 117, 'adult': False, 'source_active': True,
                        'genres': [{'id': 28, 'name': 'Action'}, {'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [28, 878], 'original_language': 'en',
                    },
                )
                e_mid = CatalogueEntity(
                    kind='movie', name='Beta Modern', image_url='/beta.jpg',
                    attributes={
                        'release_date': '2024-06-01', 'popularity': 70.0, 'vote_count': 900,
                        'vote_average': 7.5, 'runtime': 110, 'adult': False, 'source_active': True,
                        'genres': [{'id': 28, 'name': 'Action'}],
                        'genre_ids': [28], 'original_language': 'en',
                    },
                )
                e_adult = CatalogueEntity(
                    kind='movie', name='Aaa Hidden Adult', image_url='/adult.jpg',
                    attributes={
                        'release_date': '1970-01-01', 'popularity': 90.0, 'vote_count': 2000,
                        'vote_average': 8.0, 'runtime': 100, 'adult': True, 'source_active': True,
                        'genres': [{'id': 28, 'name': 'Action'}], 'genre_ids': [28],
                    },
                )
                e_series = CatalogueEntity(
                    kind='series', name='Chrono Show', image_url='/show.jpg',
                    attributes={
                        'first_air_date': today, 'popularity': 75.0, 'vote_count': 500,
                        'vote_average': 8.2, 'adult': False, 'source_active': True,
                        'genres': [{'id': 18, 'name': 'Drama'}], 'genre_ids': [18], 'original_language': 'en',
                    },
                )
                db.add_all([e_old, e_mid, e_adult, e_series])
                await db.flush()
                db.add_all([
                    CatalogueIdentity(entity_id=e_old.id, namespace='tmdb.movie', external_id='880001', source='tmdb'),
                    CatalogueIdentity(entity_id=e_mid.id, namespace='tmdb.movie', external_id='880002', source='tmdb'),
                    CatalogueIdentity(entity_id=e_adult.id, namespace='tmdb.movie', external_id='880003', source='tmdb'),
                    CatalogueIdentity(entity_id=e_series.id, namespace='tmdb.series', external_id='990001', source='tmdb'),
                    MetadataSnapshot(
                        provider='tmdb', kind='movie', external_id='880002', entity_id=e_mid.id,
                        fetched_at=now, expires_at=future_exp,
                        payload={
                            'id': 880002, 'title': 'Beta Modern', 'release_date': today,
                            'status': 'Released', 'adult': False, 'runtime': 110,
                            'popularity': 10.0, 'vote_count': 900, 'vote_average': 7.5,
                            'genres': [{'id': 28, 'name': 'Action'}], 'poster_path': '/beta.jpg',
                            'release_dates': {'results': [{'iso_3166_1': 'DE', 'release_dates': [{'type': 3, 'release_date': f'{today}T00:00:00.000Z'}]}]},
                            'watch/providers': {'results': {'DE': {'flatrate': [{'provider_id': 8, 'provider_name': 'Netflix'}]}}},
                        },
                    ),
                    MetadataSnapshot(
                        provider='tmdb', kind='movie', external_id='880004', entity_id=None,
                        fetched_at=expired_exp, expires_at=expired_exp,
                        payload={'id': 880004, 'title': 'Expired Snap', 'release_dates': {'results': []}, 'watch/providers': {'results': {}}},
                    ),
                    MetadataSnapshot(
                        provider='tmdb', kind='series', external_id='990001', entity_id=e_series.id,
                        fetched_at=now, expires_at=future_exp,
                        payload={
                            'id': 990001, 'name': 'Chrono Show', 'first_air_date': today,
                            'status': 'Returning Series', 'adult': False,
                            'popularity': 75.0, 'vote_count': 500, 'vote_average': 8.2,
                            'genres': [{'id': 18, 'name': 'Drama'}], 'poster_path': '/show.jpg',
                            'number_of_seasons': 2,
                            'seasons': [
                                {'season_number': 1, 'name': 'Arc One', 'air_date': '2024-01-01'},
                                {'season_number': 2, 'name': 'Arc Two', 'air_date': today},
                            ],
                            'networks': [{'origin_country': 'DE'}],
                            'watch/providers': {'results': {'DE': {'flatrate': [{'provider_id': 8, 'provider_name': 'Netflix'}]}}},
                        },
                    ),
                ])
                await db.commit()

            # 1) chronological_discovery uses local MetadataSnapshot for mirrored IDs and remote TMDB only for misses/expired.
            remote_detail_ids = []
            async def fake_tmdb_get(url, headers=None, params=None, cache_ttl=None):
                if '/discover/movie' in url:
                    return {
                        'total_pages': 1,
                        'results': [
                            {'id': 880002, 'title': 'Beta Modern', 'release_date': today, 'popularity': 70.0, 'vote_count': 900, 'genre_ids': [28]},
                            {'id': 880004, 'title': 'Expired Snap', 'release_date': today, 'popularity': 70.0, 'vote_count': 500, 'genre_ids': [28]},
                        ],
                    }
                if '/movie/880004' in url:
                    remote_detail_ids.append(880004)
                    return {
                        'id': 880004, 'title': 'Expired Snap', 'release_date': today, 'runtime': 95,
                        'popularity': 70.0, 'vote_count': 500, 'genres': [{'id': 28, 'name': 'Action'}],
                        'release_dates': {'results': [{'iso_3166_1': 'DE', 'release_dates': [{'type': 3, 'release_date': f'{today}T00:00:00.000Z'}]}]},
                        'watch/providers': {'results': {'DE': {'flatrate': [{'provider_id': 8}]}}},
                    }
                raise AssertionError(f'Unexpected remote TMDB call: {url}')

            with patch.object(settings, 'local_screen_search_enabled', True), \
                 patch('db.AsyncSessionLocal', fixture.Session), \
                 patch('core.tmdb._get', AsyncMock(side_effect=fake_tmdb_get)):
                _, timeline_rows = await discovery.page(
                    'movie', 'fixture',
                    dict(genres=[28], start=None, end=today, status='', provider=None, region='DE', sort='newest', min_popularity=25),
                    show_anime=True,
                )
            self.assertEqual({row['id'] for row in timeline_rows}, {880002, 880004})
            self.assertEqual(remote_detail_ids, [880004])  # 880002 hydrated locally, 880004 expired -> fetched remotely

            # 2) attach_ranked_seasons hydrates series_season from local MetadataSnapshot with 0 remote TMDB calls.
            season_rows = [{'id': None, 'tmdb_id': 990001, 'type': 'series', 'title': 'Chrono Show'}]
            with patch.object(settings, 'local_screen_search_enabled', True), \
                 patch('core.tmdb.get_show_light', AsyncMock(side_effect=AssertionError('should not hit TMDB'))):
                async with fixture.Session() as db:
                    await attach_ranked_seasons(db, season_rows, {}, {}, 'fixture')
            self.assertEqual(season_rows[0]['series_season'], {'number': 2, 'name': 'Arc Two', 'date': today})

            # 3) provider_options persists durably across in-memory cache clears.
            with patch.object(settings, 'data_dir', Path(directory)), \
                 patch.object(snapshots, '_provider_memory', tmdb._TTLCache(8)), \
                 patch('core.tmdb._get', AsyncMock(return_value={'results': [{'provider_id': 8, 'provider_name': 'Netflix'}]})) as prov_get:
                first_provs, notice1 = await snapshots.provider_options('movie', 'DE', 'fixture')
                self.assertEqual(first_provs, [{'id': 8, 'name': 'Netflix'}])
                self.assertIsNone(notice1)
                self.assertEqual(prov_get.await_count, 1)
                snapshots._provider_memory._store.clear()
                second_provs, notice2 = await snapshots.provider_options('movie', 'DE', 'fixture')
                self.assertEqual(second_provs, first_provs)
                self.assertIsNone(notice2)
                self.assertEqual(prov_get.await_count, 1)

            # 4) Curated oldest/title Browse reads CatalogueEntity locally with 0 TMDB calls and honors multi-genre AND + adult exclusion.
            policy = ScreenDiscoverySettings(True, True, 'DE', None, None, False, 'fixture', 'fixture')
            with patch.object(settings, 'local_screen_search_enabled', True), \
                 patch('core.settings_store.screen_discovery_settings', AsyncMock(return_value=policy)), \
                 patch('core.tmdb._get', AsyncMock(side_effect=AssertionError('local oldest/title should not call TMDB'))):
                oldest = (await fixture.client.get('/tracking/browse', params={
                    'media_type': 'movie', 'sort': 'oldest', 'genres': '28',
                })).raise_for_status().json()
                self.assertEqual(oldest['source'], 'local')
                self.assertEqual([r['tmdb_id'] for r in oldest['results']], [880001, 880002])
                multi = (await fixture.client.get('/tracking/browse', params={
                    'media_type': 'movie', 'sort': 'title', 'genres': '28,878',
                })).raise_for_status().json()
                self.assertEqual(multi['source'], 'local')
                self.assertEqual([r['tmdb_id'] for r in multi['results']], [880001])
        finally:
            await discovery.close()
            await tmdb.close()
            await fixture.asyncTearDown()
