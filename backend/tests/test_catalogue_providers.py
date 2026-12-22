import json
import logging
import os
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from core import catalogue_normalize as normalize
from core import catalogue_providers as providers
from core.config import settings

FIXTURES = Path(__file__).parent / "fixtures" / "catalogue"


def fixture(name):
    return json.loads((FIXTURES / (name + ".json")).read_text(encoding="utf-8"))


class NormalizationTests(unittest.TestCase):
    def test_game_gallery_excludes_typed_logos_but_keeps_artwork_and_screenshots(self):
        screenshots=[{'url':f'https://cdn.test/scene-{i}.jpg','width':1920,'height':1080} for i in range(10)]
        key_art='https://cdn.test/ar6knj.jpg'
        logo='https://cdn.test/ar627t.jpg'
        raw={'screenshots':screenshots,'artworks':[
            {'url':'https://cdn.test/black.png','image_type':6,'width':5981,'height':920},
            {'url':'https://cdn.test/white.png','image_type':5,'width':1920,'height':1080},
            {'url':'https://cdn.test/art.jpg','image_type':1,'width':1920,'height':620},
            {'url':'https://cdn.test/color.png','image_type':7,'width':5981,'height':920},
            {'url':logo,'artwork_type':7,'width':1195,'height':887},
            {'url':key_art,'image_type':3,'artwork_type':3,'width':1920,'height':1080},
            {'url':'https://cdn.test/unknown.jpg','width':256,'height':256}]}
        result=normalize.game_artwork(raw)
        self.assertEqual(result['artwork'],[key_art,'https://cdn.test/art.jpg','https://cdn.test/unknown.jpg']+[r['url'] for r in screenshots])
        self.assertEqual(result['scene_artwork'],[key_art,'https://cdn.test/art.jpg']+[r['url'] for r in screenshots])
        self.assertIn('artworks.image_type',providers.IGDB_FIELDS.split(','))
        self.assertIn('artworks.artwork_type',providers.IGDB_FIELDS.split(','))

    def test_game_scenes_use_typed_dimensions_and_keep_every_gallery_asset(self):
        raw={'id':1,'name':'Scene fixture','game_type':{'id':0},
            'screenshots':[{'url':'https://cdn.test/scene.jpg','width':1920,'height':1080}],
            'artworks':[{'url':'https://cdn.test/logo.jpg','width':5981,'height':920},
                        {'url':'https://cdn.test/square.jpg','width':256,'height':256},
                        {'url':'https://cdn.test/art.jpg','width':1920,'height':1080}]}
        attrs=normalize.normalize_igdb(raw)['work']['attributes']
        self.assertEqual(attrs['scene_artwork'],['https://cdn.test/art.jpg','https://cdn.test/scene.jpg'])
        self.assertEqual(len(attrs['artwork']),4)
        self.assertEqual(attrs['artwork'][0],'https://cdn.test/logo.jpg')
        raw['screenshots'].append({'url':'https://cdn.test/high-resolution-scene.jpg','width':3840,'height':2160})
        upgraded=normalize.normalize_igdb(raw)['work']['attributes']
        self.assertEqual(upgraded['scene_artwork'][0],'https://cdn.test/art.jpg')
        self.assertEqual(upgraded['artwork'][0],'https://cdn.test/logo.jpg')
        self.assertEqual(len(upgraded['artwork']),5)
    def test_game_platform_availability_includes_verified_ports_without_copying_remakes(self):
        raw={'id':1960,'name':'Original','game_type':{'id':0},'platforms':[{'id':7,'name':'PlayStation'}],
             'ports':[{'id':266501,'game_type':{'id':11},'platforms':[{'id':6,'name':'PC (Microsoft Windows)'}]},
                      {'id':99,'game_type':{'id':8},'platforms':[{'id':167,'name':'PlayStation 5'}]}]}
        result=normalize.normalize_igdb(raw)
        self.assertEqual([p['id'] for p in result['work']['attributes']['platforms']],['7','6'])
        self.assertEqual(result['work']['identities'],[normalize.identity('igdb.game',1960)])

    def test_game_search_resolves_editions_before_filtering_addons(self):
        from core.game_types import search_candidate
        base = {'id': 119133, 'name': 'Elden Ring', 'game_type': {'id': 0}}
        expansion = {'id': 240009, 'name': 'Erdtree', 'game_type': {'id': 2}, 'parent_game': base}
        edition = {'id': 999, 'name': 'Premium edition', 'game_type': {'id': 0}, 'version_parent': expansion}
        self.assertEqual(search_candidate(edition)['external_id'], '240009')
        self.assertEqual(search_candidate(edition)['game_class'], 'expansion')
        for raw in ({'id': 2, 'name': 'Weapon pack', 'game_type': {'id': 1}},
                    {'id': 3, 'name': 'Pack', 'game_type': {'id': 13}},
                    {'id': 4, 'name': 'Update', 'game_type': {'id': 14}},
                    {'id': 5, 'name': 'Unverified'},
                    {**expansion, 'parent_game': None},
                    {**edition, 'version_parent': 240009},
                    {**edition, 'version_parent': {}},
                    {**edition, 'version_parent': 0},
                    {**expansion, 'parent_game': {**base, 'id': True}},
                    {**edition, 'version_parent': {**expansion, 'version_parent': 123}}):
            self.assertIsNone(search_candidate(raw))

    def test_game_classification_and_pc_platform_group_are_source_scoped(self):
        from core.game_types import capabilities
        raw = {'id': 240009, 'name': 'Expansion', 'game_type': {'id': 2, 'type': 'Expansion'},
               'parent_game': {'id': 119133, 'name': 'Base', 'game_type': {'id': 0, 'type': 'Main Game'}},
               'platforms': [{'id': 6, 'name': 'PC (Microsoft Windows)'}, {'id': 14, 'name': 'Mac'},
                             {'id': 3, 'name': 'Linux', 'platform_family': {'name': 'Linux'}},
                             {'id': 167, 'name': 'PlayStation 5', 'platform_family': {'name': 'PlayStation'}}]}
        doc = normalize.normalize_igdb(raw)
        attrs = doc['work']['attributes']
        self.assertFalse(capabilities(attrs).independent)
        self.assertTrue(capabilities(attrs).expansion_page)
        self.assertEqual([p['group'] for p in attrs['platforms']], ['PC', 'PC', 'PC', 'PlayStation'])
        self.assertEqual(doc['relationships'][0]['relation'], 'expansion')
        self.assertEqual(doc['relationships'][0]['target']['attributes']['game_class'], 'game')
        for source_id, source_name in ((13, 'Pack / Addon'), (14, 'Update'), (999, 'Future unknown type')):
            raw['game_type'] = {'id': source_id, 'type': source_name}
            caps = capabilities(normalize.normalize_igdb(raw)['work']['attributes'])
            self.assertFalse(caps.searchable)
            self.assertFalse(caps.playable_child)
        raw['game_type'] = {'id': 1, 'type': 'DLC'}
        doc = normalize.normalize_igdb(raw)
        self.assertEqual(doc['relationships'][0]['relation'], 'dlc')

    def test_game_cross_reference_and_separate_character_art(self):
        doc = normalize.normalize_igdb(fixture("igdb"))
        self.assertIn(
            normalize.identity("steam.app", "292030"), doc["work"]["identities"]
        )
        self.assertTrue(any(c["character"]["image_url"] for c in doc["characters"]))
        self.assertTrue(all(r["entity"]["kind"] == "release" for r in doc["releases"]))
        self.assertTrue(any(c["role"] == "developer" for c in doc["credits"]))

    def test_book_editions_isbns_and_association_ids(self):
        doc = normalize.normalize_hardcover(fixture("hardcover"))
        self.assertEqual(doc["work"]["kind"], "book")
        self.assertTrue(doc["editions"])
        self.assertEqual(
            doc["characters"][0]["character"]["identities"][0]["external_id"], "1"
        )
        self.assertEqual(doc["relationships"][0]["target"]["kind"], "book_series")
        self.assertTrue(any(c["role"] == "author" for c in doc["credits"]))
        self.assertIsNone(normalize.isbn("9780000000000", 13))
        self.assertEqual(normalize.isbn("978-0-7475-3269-9", 13), "9780747532699")

    def test_tvdb_associations_never_become_fictional_identity(self):
        doc = normalize.normalize_tvdb(fixture("tvdb"))
        self.assertEqual(doc["characters"], [])
        self.assertEqual(
            doc["credits"][0]["contributor"]["identities"][0]["external_id"], "247831"
        )
        self.assertIn("/photo/", doc["credits"][0]["contributor"]["image_url"])
        self.assertIn(
            normalize.identity("tmdb.series", "1399"), doc["work"]["identities"]
        )

    def test_tmdb_multiple_roles_share_one_person(self):
        doc = normalize.normalize_tmdb(
            {
                "id": 1,
                "name": "Show",
                "aggregate_credits": {
                    "cast": [
                        {
                            "id": 2,
                            "name": "Actor",
                            "roles": [
                                {"credit_id": "a", "character": "One"},
                                {"credit_id": "b", "character": "Two"},
                            ],
                        }
                    ]
                },
            },
            "series",
        )
        self.assertEqual(len(doc["credits"]), 2)
        self.assertEqual(
            doc["credits"][0]["contributor"]["identities"],
            doc["credits"][1]["contributor"]["identities"],
        )
        self.assertEqual(doc["characters"], [])

    def test_rawg_steam_mapping_requires_exact_store_url(self):
        doc = normalize.normalize_rawg(fixture("rawg"))
        self.assertIn(
            normalize.identity("steam.app", "292030"), doc["work"]["identities"]
        )
        for url in (
            "https://store.steampowered.com.evil/app/292030",
            "https://evil/app/292030",
            "http://store.steampowered.com/app/292030",
            "javascript:alert(1)",
        ):
            self.assertIsNone(normalize.steam_app(url))
        self.assertIsNone(normalize.image("javascript:alert(1)"))


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_igdb_waiter_rechecks_cooldown_published_during_start_spacing(self):
        import asyncio
        providers._local_next.clear();providers._local_igdb_slots=None
        self.addCleanup(setattr,providers,'_local_igdb_slots',None)
        self.addCleanup(providers._local_next.clear)
        waiting=asyncio.Event();sleep=asyncio.sleep;http=providers.ProviderHTTP()
        async def observed_sleep(delay):
            if delay>0:waiting.set()
            await sleep(delay)
        async def load():
            async with providers.ProviderHTTP().lane('igdb'):self.fail('Ignored new cooldown')
        with patch.dict(providers.INTERVALS,{'igdb':.1}),patch.object(providers.asyncio,'sleep',observed_sleep):
            async with http.lane('igdb'):
                task=asyncio.create_task(load())
                try:
                    await asyncio.wait_for(waiting.wait(),1)
                    await http.defer('igdb',10)
                    with self.assertRaises(providers.ProviderError) as error:
                        await asyncio.wait_for(task,1)
                    self.assertEqual(error.exception.code,'rate_limited')
                    self.assertGreater(error.exception.retry_after,9)
                finally:
                    task.cancel();await asyncio.gather(task,return_exceptions=True)

    async def test_igdb_overlaps_two_requests_and_releases_cancelled_slots(self):
        import asyncio,time
        providers._local_next.clear();providers._local_igdb_slots=None
        self.addCleanup(setattr,providers,'_local_igdb_slots',None)
        self.addCleanup(providers._local_next.clear)
        release=asyncio.Event();two_started=asyncio.Event();starts=[]
        async def load():
            async with providers.ProviderHTTP().lane('igdb'):
                starts.append(time.monotonic())
                if len(starts)>=2:two_started.set()
                await release.wait()
        with patch.dict(providers.INTERVALS,{'igdb':.02}):
            tasks=[asyncio.create_task(load()) for _ in range(3)]
            try:
                await asyncio.wait_for(two_started.wait(),1)
                self.assertEqual(len(starts),2)
                self.assertGreaterEqual(starts[1]-starts[0],.019)
                tasks[0].cancel();await asyncio.gather(tasks[0],return_exceptions=True)
                # A cancelled HTTP owner releases its slot for the third caller.
                release.set();await asyncio.wait_for(asyncio.gather(*tasks[1:]),1)
                self.assertEqual(len(starts),3)
                await providers.ProviderHTTP().defer('igdb',10)
                with self.assertRaises(providers.ProviderError) as error:
                    async with providers.ProviderHTTP().lane('igdb'):self.fail('Ignored shared cooldown')
                self.assertEqual(error.exception.code,'rate_limited')
            finally:
                release.set()
                for task in tasks:task.cancel()
                await asyncio.gather(*tasks,return_exceptions=True)

    async def test_igdb_start_spacing_does_not_add_a_pause_after_slow_io_or_shorten_deferral(self):
        import asyncio,time
        providers._local_next.clear()
        http=providers.ProviderHTTP()
        with patch.dict(providers.INTERVALS,{'igdb':.01}):
            async with http.lane('igdb'):
                await asyncio.sleep(.025)
            self.assertLess(providers._local_next['igdb'],time.monotonic())
            async with http.lane('igdb'):
                await http.defer('igdb',2)
                deferred=providers._local_next['igdb']
            self.assertGreaterEqual(providers._local_next['igdb'],deferred)
        providers._local_next.clear()

    async def test_wikidata_query_cooldown_does_not_block_exact_entity_reads(self):
        providers._local_next.clear()
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
            httpx.Response(429,headers={'Retry-After':'300'},json={}) if request.url.host=='query.wikidata.org'
            else httpx.Response(200,json={'entities':{}}))) as client:
            api=providers.ProviderHTTP(client)
            with self.assertRaises(providers.ProviderError):
                await api.request('wikidata','POST','https://query.wikidata.org/sparql',data={'query':'fixture'},cache=False)
            self.assertEqual(await api.request('wikidata','GET','https://www.wikidata.org/w/api.php',cache=False),{'entities':{}})
        providers._local_next.clear()
    async def test_tvdb_enriches_principals_and_verified_studios_without_fetching_supporting_people(self):
        from core import tvdb
        raw={'id':1,'name':'Movie','characters':[
            {'id':1,'peopleId':88,'personName':'Director','peopleType':'Director','type':1,'sort':1},
            *[{'id':i+2,'peopleId':i+100,'personName':f'Assistant {i}',
               'peopleType':'Production Assistant','type':1} for i in range(80)]],
            'companies':{'studio':[{'id':5,'name':'Studio, LLC'}]}}
        company={'id':5,'remoteIds':[{'sourceName':'TheMovieDB.com','id':'99'}]}
        adapter=providers.CatalogueProviders(providers.ProviderHTTP(),tvdb_key='fixture')
        with patch.object(tvdb,'get_movie',AsyncMock(return_value=raw)), \
             patch.object(tvdb,'get_person',AsyncMock(return_value={'id':88})) as people, \
             patch.object(tvdb,'get_company',AsyncMock(return_value=company)) as companies:
            doc,_=await adapter.detail('tvdb','movie','1')
        people.assert_awaited_once_with(88,'fixture')
        companies.assert_awaited_once_with(5,'fixture')
        self.assertEqual(len(doc['credits']),82)
        studio=next(c for c in doc['credits'] if c['contributor']['kind']=='organization')
        self.assertIn({'namespace':'tmdb.company','external_id':'99'},studio['contributor']['identities'])

    def test_ambiguous_tvdb_person_ids_cannot_bridge(self):
        from core.person_identities import tvdb_person_ids
        imdb = {'sourceName':'IMDB', 'id':'nm77'}
        self.assertEqual(tvdb_person_ids({'remoteIds':[imdb, imdb, None, {'sourceName':'IMDB','id':'tt88'}]}),
                         {'imdb.person':'nm77'})
        self.assertEqual(tvdb_person_ids({'remoteIds':[imdb, {'sourceName':'IMDB','id':'nm88'},
            {'sourceName':'TheMovieDB.com','id':'99'}]}), {})

    async def test_tvdb_principal_staff_and_cast_receive_verified_person_cross_references(self):
        from core import tvdb
        raw={'id':1,'name':'Movie','characters':[
            {'id':1,'peopleId':88,'personName':'Director','peopleType':'Director','type':1,'sort':1},
            {'id':2,'peopleId':89,'personName':'Actor','peopleType':'Actor','type':3,'sort':2}]}
        async def profile(native,key):
            return {'id':native,'remoteIds':[{'sourceName':'TheMovieDB.com','id':str(native+100)},
                {'sourceName':'IMDB','id':f'nm{native}'}]}
        adapter=providers.CatalogueProviders(providers.ProviderHTTP(),tvdb_key='fixture')
        with patch.object(tvdb,'get_movie',AsyncMock(return_value=raw)), patch.object(tvdb,'get_person',AsyncMock(side_effect=profile)) as fetch:
            doc,_=await adapter.detail('tvdb','movie','1')
            self.assertEqual(fetch.await_count,2)
            self.assertEqual({tuple((i['namespace'],i['external_id']) for i in c['contributor']['identities']) for c in doc['credits']},
                {(('tvdb.person','88'),('tmdb.person','188'),('imdb.person','nm88')),
                 (('tvdb.person','89'),('tmdb.person','189'),('imdb.person','nm89'))})
        with patch.object(tvdb,'get_movie',AsyncMock(return_value=raw)), patch.object(tvdb,'get_person',AsyncMock(return_value={'id':999,'remoteIds':[{'sourceName':'TheMovieDB.com','id':'525'}]})):
            doc,_=await adapter.detail('tvdb','movie','1')
            self.assertTrue(all(len(c['contributor']['identities'])==1 for c in doc['credits']))

    def setUp(self):
        self.keys = patch.multiple(
            settings,
            igdb_client_id="fake-client",
            igdb_client_secret="fake-secret",
            hardcover_api_key="fake-hc",
            rawg_api_key="fake-rawg",
            itad_api_key="fake-itad",
        )
        self.keys.start()
        self.addCleanup(self.keys.stop)
        self.intervals = patch.dict(
            providers.INTERVALS, {k: 0 for k in providers.INTERVALS}
        )
        self.intervals.start()
        self.addCleanup(self.intervals.stop)
        providers._cache.clear()
        providers._local_next.clear()
        providers._local_locks.clear()
        providers._tokens.clear()
        providers._token_locks.clear()

    async def test_imdb_character_person_lookup_uses_access_token_and_rejects_ambiguity(self):
        from core.screen_character_art import resolve_imdb_person
        def handle(request):
            self.assertEqual(request.headers['Authorization'],'Bearer fixture-access-token')
            self.assertNotIn('api_key',request.url.params)
            self.assertEqual(request.url.params['external_source'],'imdb_id')
            return httpx.Response(200,json={'person_results':[{'id':100}]} if request.url.path.endswith('nm100')
                else {'person_results':[{'id':100},{'id':200}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            adapter=providers.CatalogueProviders(providers.ProviderHTTP(client),tmdb_key='fixture-access-token')
            self.assertEqual(await resolve_imdb_person(adapter,'nm100'),100)
            self.assertIsNone(await resolve_imdb_person(adapter,'nm200'))

    async def test_steam_only_low_date_and_unchanged_link(self):
        requests = []

        def handle(request):
            requests.append(request)
            names = {
                "/games/lookup/v1": "itad-lookup",
                "/games/prices/v3": "itad-prices",
                "/games/storelow/v2": "itad-storelow",
            }
            data = fixture(names[request.url.path])
            if request.url.path == "/games/prices/v3":
                data[0]["deals"].append(
                    {"shop": {"id": 35}, "price": {"amount": 0.01}, "url": "wrong"}
                )
                self.assertEqual(request.url.params["shops"], "61")
                self.assertIsInstance(json.loads(request.content), list)
            return httpx.Response(200, json=data)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            adapter = providers.CatalogueProviders(providers.ProviderHTTP(client))
            result = await adapter.steam_prices("292030", "DE")
        self.assertEqual(result["historical_low"]["amountInt"], 299)
        self.assertEqual(result["historical_low_at"], "2024-06-27T19:30:27+02:00")
        self.assertEqual(result["url"], fixture("itad-prices")[0]["deals"][0]["url"])
        self.assertEqual(requests[0].url.params["appid"], "292030")

    async def test_oversized_response_stops_stream_and_closes_without_caching(self):
        class Body(httpx.AsyncByteStream):
            consumed = 0
            closed = False

            async def __aiter__(self):
                for _ in range(20):
                    self.consumed += 1
                    yield b"x" * 65536

            async def aclose(self):
                self.closed = True

        for advertised in (False, True):
            body = Body()
            headers = {"Content-Length": "9999999"} if advertised else {}
            with patch.object(providers, "MAX_RESPONSE_BYTES", 100000):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda r: httpx.Response(200, headers=headers, stream=body)
                    )
                ) as client:
                    with self.assertRaisesRegex(
                        providers.ProviderError, "^payload_too_large$"
                    ):
                        await providers.ProviderHTTP(client).request(
                            "rawg", "GET", "https://api.rawg.io/test"
                        )
            self.assertEqual(body.consumed, 0 if advertised else 2)
            self.assertTrue(body.closed)
            self.assertEqual(len(providers._cache), 0)

    async def test_cache_has_a_total_byte_bound_and_date_retry_after_is_respected(self):
        calls = []

        def handle(request):
            calls.append(request)
            return httpx.Response(200, json={"text": "x" * 200})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            api = providers.ProviderHTTP(client)
            with (
                patch.object(providers, "MAX_CACHE_BYTES", 300),
                patch.object(providers.asyncio, "sleep", new=AsyncMock()),
            ):
                await api.request("rawg", "GET", "https://api.rawg.io/one")
                await api.request("rawg", "GET", "https://api.rawg.io/two")
                self.assertLessEqual(
                    sum(len(v[1]) for v in providers._cache.values()), 300
                )
                await api.request("rawg", "GET", "https://api.rawg.io/one")
                self.assertEqual(len(calls), 3)
        retry = format_datetime(
            datetime.now(timezone.utc) + timedelta(minutes=10), usegmt=True
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, headers={"Retry-After": retry}, json={})
            )
        ) as client:
            with self.assertRaises(providers.ProviderError) as ctx:
                await providers.ProviderHTTP(client).request(
                    "itad", "GET", "https://api.isthereanydeal.com/throttled"
                )
            self.assertGreater(ctx.exception.retry_after, 590)
            self.assertLessEqual(ctx.exception.retry_after, 600)

    async def test_game_edition_retains_native_and_steam_aliases_on_parent_work(self):
        adapter = providers.CatalogueProviders()
        version = {
            "id": 43,
            "name": "Edition",
            "version_parent": 42,
            "external_games": [
                {
                    "uid": "123",
                    "url": "https://store.steampowered.com/app/123/",
                    "external_game_source": {"name": "Steam"},
                }
            ],
        }
        adapter.igdb = AsyncMock(side_effect=[[version], [{"id": 42, "name": "Base"}]])
        adapter._igdb_pages = AsyncMock(return_value=([], True))
        doc, raw = await adapter.detail("igdb", "game", "43")
        self.assertEqual(doc["work"]["name"], "Base")
        self.assertIn(normalize.identity("igdb.game", 43), doc["work"]["identities"])
        self.assertIn(normalize.identity("steam.app", 123), doc["work"]["identities"])
        base = {"id": 42, "name": "Base", "external_games": [{
            "uid": "456", "url": "https://store.steampowered.com/app/456/",
            "external_game_source": {"name": "Steam"},
        }]}
        adapter.igdb = AsyncMock(side_effect=[[version], [base]])
        doc, _ = await adapter.detail("igdb", "game", "43")
        self.assertIn(normalize.identity("steam.app", 456), doc["work"]["identities"])
        self.assertNotIn(normalize.identity("steam.app", 123), doc["work"]["identities"])
        self.assertEqual(doc["releases"][0]["entity"]["attributes"]["source_identity_candidates"],
                         [normalize.identity("steam.app", 123)])
        self.assertEqual(
            doc["releases"][0]["entity"]["identities"],
            [normalize.identity("igdb.game_version", 43)],
        )
        related = normalize.normalize_igdb(
            {
                "id": 1,
                "name": "Other",
                "similar_games": [
                    {
                        "id": 43,
                        "name": "Edition",
                        "version_parent": {"id": 42, "name": "Base"},
                    }
                ],
            }
        )
        self.assertEqual(
            related["relationships"][0]["target"]["identities"],
            [normalize.identity("igdb.game", 42), normalize.identity("igdb.game", 43)],
        )

    async def test_igdb_expired_token_exchanges_once_and_does_not_recurse(self):
        calls = []

        def handle(request):
            calls.append(request.url.host)
            if request.url.host == "id.twitch.tv":
                return httpx.Response(
                    200, json={"access_token": "fake-token", "expires_in": 3600}
                )
            return httpx.Response(401, json={"secret": "must not escape"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            adapter = providers.CatalogueProviders(providers.ProviderHTTP(client))
            with self.assertRaises(providers.ProviderError) as context:
                await adapter.igdb("games", "fields id; limit 1;")
        self.assertEqual(str(context.exception), "unauthorized")
        self.assertEqual(len(calls), 4)

    async def test_hardcover_errors_are_not_empty_success_and_not_logged(self):
        def handle(request):
            return httpx.Response(
                200, json={"errors": [{"message": "private-token-value"}]}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            adapter = providers.CatalogueProviders(providers.ProviderHTTP(client))
            with self.assertRaisesRegex(providers.ProviderError, "^graphql_error$"):
                await adapter.hardcover("query { books {id} }")
        record = logging.LogRecord(
            "httpx",
            20,
            "",
            1,
            "GET https://api.rawg.io/api/games?key=private-token-value",
            (),
            None,
        )
        self.assertFalse(providers._PrivateRequests().filter(record))

    async def test_retry_budget_cache_and_large_retry_after(self):
        calls = []

        def handle(request):
            calls.append(request)
            return httpx.Response(503 if len(calls) < 3 else 200, json={"results": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            api = providers.ProviderHTTP(client)
            with patch.object(providers.asyncio, "sleep", new=AsyncMock()):
                await api.request("rawg", "GET", "https://api.rawg.io/api/games")
                await api.request("rawg", "GET", "https://api.rawg.io/api/games")
            self.assertEqual(len(calls), 3)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, headers={"Retry-After": "300"}, json={})
            )
        ) as client:
            with self.assertRaises(providers.ProviderError) as ctx:
                await providers.ProviderHTTP(client).request(
                    "itad", "GET", "https://api.isthereanydeal.com/test"
                )
            self.assertEqual(ctx.exception.retry_after, 300)
            # A different title must share the cooldown rather than hit the provider again.
            with self.assertRaises(providers.ProviderError) as cooled:
                await providers.ProviderHTTP(client).request(
                    'itad', 'GET', 'https://api.isthereanydeal.com/another-title'
                )
            self.assertGreater(cooled.exception.retry_after, 290)

    async def test_pagination_is_bounded_and_coverage_explicit(self):
        adapter = providers.CatalogueProviders()
        adapter.igdb = AsyncMock(return_value=[{"id": i} for i in range(50)])
        rows, complete = await adapter._igdb_pages("characters", "fields id;")
        self.assertEqual(len(rows), 250)
        self.assertFalse(complete)
        self.assertEqual(adapter.igdb.await_count, 5)
        adapter.hardcover = AsyncMock(
            return_value={"editions": [{"id": i} for i in range(50)]}
        )
        rows, complete = await adapter._hc_pages("editions", "book_id:{_eq:1}", "id")
        self.assertEqual(len(rows), 250)
        self.assertFalse(complete)
        self.assertEqual(adapter.hardcover.await_count, 5)

    async def test_hardcover_editions_resume_without_claiming_full_coverage(self):
        adapter = providers.CatalogueProviders()
        adapter.hardcover = AsyncMock(
            side_effect=[
                {"books": [{"id": 2, "canonical_id": 3, "title": "Alias"}]},
                {"books": [{"id": 3, "title": "Canonical"}]},
                {"editions": [{"id": i, "title": "Edition"} for i in range(50)]},
            ]
        )
        adapter._hc_pages = AsyncMock(return_value=([], True))
        doc, raw = await adapter.book_editions_page(2, 6)
        self.assertEqual(doc["work"]["identities"][-1]["external_id"], "2")
        self.assertEqual(raw["_coverage"]["next_edition_page"], 7)
        self.assertEqual(len(doc["editions"]), 50)
        self.assertIn("offset:250", adapter.hardcover.call_args.args[0])
        self.assertIn("book_id:{_eq:3}", adapter.hardcover.call_args.args[0])

    async def test_rejects_unsupported_provider_kind_and_query_injection(self):
        adapter = providers.CatalogueProviders()
        with self.assertRaisesRegex(providers.ProviderError, "unsupported"):
            await adapter.detail("rawg", "book", "1")
        with self.assertRaisesRegex(providers.ProviderError, "invalid_request"):
            await adapter.detail("igdb", "game", "1; drop")
        adapter.igdb = AsyncMock(return_value=[])
        await adapter.search("igdb", "game", 'x"; fields *; //', 1, 2)
        self.assertIn('search "x\\"; fields *; //";', adapter.igdb.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
