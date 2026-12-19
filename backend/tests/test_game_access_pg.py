"""Approval, revocation and non-public Games response paths in disposable PG."""
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import event, select

import test_games_pg as fixture
from core import contributor_search
from core import game_public_detail, read_models, share_preview
from core.security import create_session_token
from core.share_preview import card_data
from models import GlobalSettings, User
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, CatalogueRelationship
from routers.admin import router as admin_router
from routers.auth import router as auth_router
from routers.sharing import router as sharing_router


@unittest.skipUnless(fixture.URL, 'Requires explicit disposable Games PostgreSQL')
class GameAccessTests(unittest.IsolatedAsyncioTestCase):
    cleanup = fixture.GamesDatabaseTests.cleanup
    async def asyncSetUp(self):
        await fixture.GamesDatabaseTests.asyncSetUp(self)
        self.client._transport.app.include_router(admin_router, prefix='/admin')
        self.user.is_admin = True
        self.other.games_access = False
        async with self.Session() as db:
            other = await db.get(User,self.other.id)
            other.games_access = False
            owner = await db.get(User, self.user.id)
            owner.is_admin = True
            person = CatalogueEntity(kind='person', name='Restricted performer')
            db.add(person)
            await db.flush()
            self.person_id = person.id
            db.add(CatalogueCredit(work_id=self.base, contributor_id=person.id,
                provider='imdb', source_key='fixture-credit', role='voice_actor'))
            await db.commit()

    async def test_default_denial_admin_grant_and_revocation_preserve_saved_data(self):
        self.assertFalse(self.other.games_access)
        self.viewer = self.other
        path = f'/catalogue/entities/{self.base}/details'
        self.assertEqual((await self.client.get(path)).status_code, 403)
        self.assertEqual((await self.client.patch(f'/admin/users/{self.other.id}/games-access', json={'approved': True})).status_code, 403)
        self.viewer = self.user
        response = await self.client.patch(f'/admin/users/{self.other.id}/games-access', json={'approved': True})
        self.assertEqual(response.status_code, 200, response.text)
        async with self.Session() as db:
            self.viewer = await db.get(User, self.other.id)
            self.assertEqual(self.viewer.games_approved_by, self.user.id)
            self.assertIsNotNone(self.viewer.games_approved_at)
        self.assertEqual((await self.client.patch(f'/tracking/games/entries/{self.base}', json={'status':'playing','notes':'retained'})).status_code, 200)
        self.assertEqual((await self.client.get(path)).status_code, 200)
        self.viewer = self.user
        self.assertEqual((await self.client.patch(f'/admin/users/{self.other.id}/games-access', json={'approved':False})).status_code, 200)
        async with self.Session() as db:
            self.viewer = await db.get(User, self.other.id)
        self.assertEqual((await self.client.get(path)).status_code, 403)
        self.assertEqual((await self.client.get('/tracking/games/users/other/list')).status_code, 403)
        async with self.Session() as db:
            from models.games import GameEntry
            entry = await db.scalar(select(GameEntry).where(GameEntry.user_id==self.other.id))
            self.assertEqual(entry.notes, 'retained')

    async def test_denied_routes_do_not_call_providers_or_expose_shared_game_evidence(self):
        self.viewer = self.other
        with patch('core.game_discovery.search', AsyncMock()) as provider:
            for url in [f'/catalogue/entities/{self.base}', f'/catalogue/entities/{self.base}/credits',
                        f'/catalogue/entities/{self.person_id}', f'/catalogue/entities/{self.person_id}/sources',
                        '/catalogue/search?kind=game&q=Elden']:
                response = await self.client.get(url)
                self.assertEqual(response.status_code, 403, (url,response.text))
                self.assertNotIn('Restricted performer',response.text)
            provider.assert_not_awaited()
        with patch.object(contributor_search,'game_matches',AsyncMock()) as games:
            async with self.Session() as db:
                with self.assertRaises(HTTPException) as denied:
                    await contributor_search.search_contributors(db,self.other,'Restricted','actor','game')
                self.assertEqual(denied.exception.status_code,403)
            games.assert_not_awaited()

    async def test_public_game_keeps_credits_private_and_embeds_use_overall_score(self):
        await fixture.GamesDatabaseTests.install_public_game_read_models(self)
        self.client._transport.app.include_router(sharing_router)
        public = f'/catalogue/entities/{self.base}/public-details'
        credits = f'/tracking/games/works/{self.base}/credits'
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, self.base)
            ranked = 'https://images.igdb.com/igdb/image/upload/t_original/ranked.jpg'
            selected = 'https://images.igdb.com/igdb/image/upload/t_original/selected.jpg'
            work.attributes = {**work.attributes, 'artwork_policy_version': 1, 'backdrop_path': selected,
                'scene_artwork': [ranked, 'https://images.igdb.com/igdb/image/upload/t_original/second.jpg'],
                'game_ratings': {'steam_app_id': '1245620',
                'all_time': {'positive': 91, 'total': 100}, 'recent': {'positive': 10, 'total': 100},
                'critic': {'score': 95, 'source': 'steam_store'}},
                'game_info': {'steam_app_id': '1245620', 'requirements': {
                    'platform': 'PC', 'source': 'steam', 'minimum': [{'label': 'Memory', 'value': '12 GB'}]}}}
        self.viewer = None
        params = {'path': f'/games/{self.base}'}
        statements = []

        def record(conn, cursor, statement, params, context, many):
            statements.append(statement)

        with patch('core.media_details._work_credits', side_effect=AssertionError('Public view tried to read credits')):
            cold = await self.client.get(public)
            self.assertEqual(cold.status_code, 200, cold.text)
            self.assertFalse(cold.json()['tracking_available'])
            self.assertEqual(cold.json()['backdrop_mobile'], selected)
            self.assertEqual(cold.json()['ranked_scene'], ranked)
            self.assertEqual(cold.json()['game_ratings']['all_time']['positive'], 91)
            self.assertEqual(cold.json()['game_ratings']['recent']['positive'], 10)
            self.assertFalse(cold.json()['game_rating_status']['pending'])
            self.assertEqual(cold.json()['game_offer_context']['country_source'], 'fallback')
            self.assertTrue(cold.json()['game_info']['requirements_available'])
            self.assertNotIn('requirements', cold.json()['game_info'])
            for field in ('entry', 'people', 'organizations', 'game_state', 'friends'):
                self.assertNotIn(f'"{field}"', cold.text)
            async with self.Session() as db:
                document = await read_models.read_document(db, game_public_detail.key(self.base), allow_stale=False)
                self.assertNotIn('people', document.payload)
            event.listen(self.engine.sync_engine, 'before_cursor_execute', record)
            try:
                warm = await self.client.get(public)
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', record)
            self.assertEqual(warm.json(), cold.json())
            self.assertEqual(len(statements), 1)
            work = f'/tracking/games/works/{self.base}'
            with patch('core.game_info.view', side_effect=AssertionError('Public view tried to queue store info')):
                info = (await self.client.get(work+'/info')).raise_for_status().json()['info']
                direct = (await self.client.get(public, params={'include_requirements': True})).raise_for_status().json()
                self.assertEqual(info, direct['game_info'])
                self.assertEqual(info['requirements']['minimum'][0]['value'], '12 GB')
            self.assertEqual((await self.client.get(work+'/ratings')).raise_for_status().json()['ratings'],
                cold.json()['game_ratings'])
            self.assertTrue(cold.json()['has_game_children'])
            children = (await self.client.get(work+'/children')).raise_for_status().json()['results']
            self.assertTrue(children)
            self.assertTrue(all('game_state' not in row and 'entry' not in row for row in children))
            metadata = await self.client.get('/sharing/metadata', params=params)
            self.assertIn('91% Steam · All time', metadata.json()['description'])
            self.assertNotIn('Restricted performer', metadata.text)
            with patch.object(share_preview, 'fetch_image', AsyncMock(return_value=None)):
                image = await self.client.get('/sharing/image', params=params)
            self.assertEqual(image.status_code, 200)
            self.assertEqual(image.headers['content-type'], 'image/jpeg')
        self.assertEqual((await self.client.get(credits)).status_code, 401)
        self.viewer = self.other
        self.assertEqual((await self.client.get(public)).json(), cold.json())
        self.assertEqual((await self.client.get(credits)).status_code, 403)
        self.viewer = self.user
        self.assertIn('Restricted performer', (await self.client.get(credits)).text)

        async with self.Session.begin() as db:
            db.add(CatalogueIdentity(entity_id=self.base, namespace='steam.app', external_id='999999', source='reviewed'))
            work = await db.get(CatalogueEntity, self.base)
            work.attributes = {**work.attributes, 'steam_primary_app_id': '999999'}
        rebound = await self.client.get('/sharing/metadata', params=params)
        self.assertNotIn('91%', rebound.json()['description'])
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, self.base)
            previous = work.attributes['game_ratings']
            work.attributes = {**work.attributes, 'steam_primary_app_id': '1245620',
                               'game_ratings': {key: value for key, value in previous.items() if key != 'all_time'}}
        metadata = await self.client.get('/sharing/metadata', params=params)
        self.assertIn('95/100 Metacritic', metadata.json()['description'])
        self.assertNotIn('Steam', metadata.json()['description'])
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, self.base)
            previous = work.attributes['game_ratings']
            work.attributes = {**work.attributes, 'game_ratings': {key: value for key, value in previous.items() if key != 'critic'}}
        metadata = await self.client.get('/sharing/metadata', params=params)
        self.assertEqual(metadata.json()['description'], 'Game')
        async with self.Session.begin() as db:
            settings = await db.get(GlobalSettings, 1)
            settings.enable_logged_out_navigation = False
        for endpoint in ('metadata', 'image'):
            self.assertEqual((await self.client.get(f'/sharing/{endpoint}', params=params)).status_code, 401)
        self.viewer = None
        self.assertEqual((await self.client.get(public)).status_code, 401)
        self.assertEqual((await self.client.get(f'/tracking/games/works/{self.base}/info')).status_code,401)

    async def test_game_contributor_and_profile_previews_still_require_approval(self):
        async with self.Session() as db:
            for path in [f'/actors/catalogue:{self.person_id}?media_type=game', '/user/player/games']:
                with self.assertRaises(HTTPException) as denied:
                    await card_data(db,path)
                self.assertEqual(denied.exception.status_code,403)
        self.viewer = None
        self.assertEqual((await self.client.get(f'/catalogue/entities/{self.base}/details')).status_code,403)
        self.assertEqual((await self.client.get('/tracking/people/player/header')).status_code,200)

    async def test_public_related_cards_follow_current_anime_visibility(self):
        await fixture.GamesDatabaseTests.install_public_game_read_models(self)
        async with self.Session.begin() as db:
            anime = CatalogueEntity(kind='series', name='Related animation',
                                    attributes={'genres': ['Animation'], 'origin_country': ['JP']})
            db.add(anime)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=anime.id, namespace='tmdb.series', external_id='123456', source='tmdb'))
            db.add(CatalogueRelationship(source_id=self.base, target_id=anime.id, relation='adaptation', provider='reviewed'))
            settings = await db.get(GlobalSettings, 1)
            settings.show_anime = False
        self.viewer = None
        public = f'/catalogue/entities/{self.base}/public-details'
        self.assertEqual((await self.client.get(public)).raise_for_status().json()['relations'], [])
        async with self.Session.begin() as db:
            settings = await db.get(GlobalSettings, 1)
            settings.show_anime = True
        cards = (await self.client.get(public)).raise_for_status().json()['relations']
        self.assertEqual([row['title'] for row in cards], ['Related animation'])
        self.assertNotIn('_anime', cards[0])

    async def test_composed_game_detail_observes_approval_and_publishes_public_fallback(self):
        await fixture.GamesDatabaseTests.install_public_game_read_models(self)
        self.client._transport.app.include_router(auth_router, prefix='/auth')
        self.viewer = self.other
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.other)
        path = f'/auth/page-context/detail/game/{self.base}'
        public = (await self.client.get(path)).raise_for_status().json()
        self.assertFalse(public['user']['can_access_games'])
        public_detail = public['detail']['data']
        self.assertFalse(public_detail['tracking_available'])
        self.assertNotIn('people', public_detail)
        self.assertNotIn('entry', public_detail)
        async with self.Session.begin() as db:
            document = await read_models.read_document(db, game_public_detail.key(self.base), allow_stale=False)
            self.assertIsNotNone(document)
            user = await db.get(User, self.other.id)
            user.games_access = True

        approved = (await self.client.get(path)).raise_for_status().json()
        self.assertTrue(approved['user']['can_access_games'])
        self.assertEqual(approved['detail']['data']['subject'], public_detail['subject'])
        self.assertIn('people', approved['detail']['data'])
        with patch('core.catalogue_detail_reader.read_media_detail', side_effect=HTTPException(503, 'Provider unavailable')) as reader:
            failed = (await self.client.get(path)).raise_for_status().json()
            self.assertTrue(failed['user']['can_access_games'])
            self.assertEqual(failed['detail'], {'status_code': 503, 'data': None})
            reader.assert_awaited_once()
        async with self.Session.begin() as db:
            book = CatalogueEntity(kind='book', name='Book outside Games')
            db.add(book)
            await db.flush()
            book_id = book.id
        book_response = await self.client.get(f'/auth/page-context/detail/game/{book_id}')
        self.assertEqual(book_response.raise_for_status().json()['detail'], {'status_code': 404, 'data': None})
        async with self.Session.begin() as db:
            user = await db.get(User, self.other.id)
            user.games_access = False
        downgraded = (await self.client.get(path)).raise_for_status().json()
        self.assertFalse(downgraded['user']['can_access_games'])
        self.assertEqual(downgraded['detail']['data'], public_detail)

    async def test_environment_default_is_only_applied_to_new_accounts(self):
        from core.account_defaults import initialize_account_defaults
        with patch('core.config.settings.new_accounts_games_access',True):
            async with self.Session() as db:
                new = User(username='new-player',email='new@example.test',api_key='new-key')
                db.add(new)
                await db.flush()
                initialize_account_defaults(db,new)
                await db.commit()
                self.assertTrue(new.games_access)
                existing = await db.get(User,self.other.id)
                self.assertFalse(existing.games_access)

    async def test_imdb_read_paths_require_approval_and_binding_requires_an_admin_review(self):
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.base,namespace='igdb.game',external_id='10',source='igdb'))
            await db.commit()
        base=f'/tracking/games/works/{self.base}'
        self.viewer=self.other
        with patch('core.game_imdb_source.IMDbGameSource.title',AsyncMock()) as source:
            self.assertEqual((await self.client.get('/catalogue/resolve?namespace=igdb.game&external_id=10')).status_code,403)
            self.assertEqual((await self.client.get(f'/catalogue/characters?work_id={self.base}')).status_code,403)
            with patch('core.catalogue.refresh_prices',AsyncMock()) as prices:
                self.assertEqual((await self.client.post(f'/catalogue/entities/{self.base}/steam-prices/10')).status_code,403)
                prices.assert_not_awaited()
            for path in ['/credits','/imdb','/imdb/candidates?q=Elden','/imdb/candidates/tt123']:
                self.assertEqual((await self.client.get(base+path)).status_code,403,path)
            self.assertEqual((await self.client.get('/tracking/games/people/nm1/imdb')).status_code,403)
            self.assertEqual((await self.client.get('/tracking/games/companies/1/works/status')).status_code,403)
            for suffix in ['/titles','/titles/tt123']:
                self.assertEqual((await self.client.get('/tracking/games/people/nm1/imdb'+suffix)).status_code,403)
            self.other.games_access=True
            self.assertEqual((await self.client.get(base+'/credits')).status_code,200)
            self.assertEqual((await self.client.get(base+'/imdb')).status_code,200)
            self.assertEqual((await self.client.get(base+'/imdb/candidates?q=Elden')).status_code,403)
            for suffix in ['/titles','/titles/tt123']:
                self.assertEqual((await self.client.get('/tracking/games/people/nm1/imdb'+suffix)).status_code,403)
            self.assertEqual((await self.client.post(base+'/imdb',json={'imdb_id':'tt123',
                'reason':'Verified identity','confirmed_game_and_edition':True})).status_code,403)
            source.assert_not_awaited()
            self.viewer=self.user
            self.assertEqual((await self.client.post(base+'/imdb',json={'imdb_id':'tt123','reason':'Verified identity'})).status_code,422)
            source.return_value={'id':'tt123','titleText':{'text':'Game'},'titleType':{'id':'videoGame'}}
            response=await self.client.post(base+'/imdb',json={'imdb_id':'tt123','reason':'Reviewed game and edition',
                'confirmed_game_and_edition':True})
            self.assertEqual(response.status_code,200,response.text)
            self.assertTrue(response.json()['binding']['reviewed'])
        self.viewer=self.other
        body=(await self.client.get(base+'/imdb')).json()
        self.assertNotIn('evidence',body['binding'])

    async def test_admin_review_only_selects_cached_video_game_members(self):
        from datetime import timedelta
        from core.game_imdb_enrichment import now
        from core.game_imdb_review import write_index
        from models.catalogue import MetadataSnapshot
        native='nm123';generation='a'*32
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.person_id,namespace='imdb.person',external_id=native,source='reviewed'))
            db.add_all([
                MetadataSnapshot(provider='imdb',kind='game_person_job',external_id=native,entity_id=self.person_id,
                    coverage={'complete':True,'state':'complete'},expires_at=now()+timedelta(days=30)),
                MetadataSnapshot(provider='imdb',kind='game_person_credits',external_id=native,entity_id=self.person_id,
                    payload={'generation':generation,'index_generation':generation},coverage={'source_complete':True})])
            await write_index(db,native,generation,[{'title':{'id':'tt123','titleType':{'id':'videoGame'},
                'titleText':{'text':'Unmapped game'}},'category':{'id':'actor'}}],entity_id=self.person_id)
            await db.commit()
        path=f'/tracking/games/people/{native}/imdb/titles'
        response=await self.client.get(path)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['total'],1)
        self.assertEqual((await self.client.get(path+'/tt123')).status_code,200)
        self.assertEqual((await self.client.get(path+'/tt999')).status_code,404)
        self.assertEqual((await self.client.get(path,params={'generation':'b'*32})).status_code,409)
