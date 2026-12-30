"""Actual mt058 schema, API/privacy and race checks in disposable PostgreSQL."""
import asyncio
import importlib
import os
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'games-test-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

import httpx
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
import pg_template_cache

from core import game_tracking
from db import get_db
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user, get_tracking_write_user
from models import Base, GlobalSettings, User, UserProfileData, Follow
from models.base import PrivacyLevel
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueRelationship, MetadataSnapshot
from models.games import GameAchievement, GameChildState, GameEntry, GameFavorite, GameActivity
from routers.games import router
from routers.tracking import router as preferences_router
from routers.catalogue import router as catalogue_router
from routers.profile import router as profile_router
from schemas_games import ChildPatch

URL = os.getenv('GAMES_TEST_DATABASE_URL')


def asset(identifier=1):
    return {
        "id": identifier, "url": f"https://cdn2.steamgriddb.com/hero/{identifier}.png",
        "width": 1920, "height": 620, "style": "alternate", "mime": "image/png", "language": "en",
    }


@unittest.skipUnless(URL, 'Requires explicit disposable games PostgreSQL')
class GamesDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def install_public_game_read_models(self):
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for version in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation',
                                'mt109_movie_detail_sources',
                                'mt110_series_detail_sources', 'mt111_game_detail_sources',
                                'mt150_read_model_field_scopes'):
                    importlib.import_module(f'migrations.versions.{version}').upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)

    async def test_port_details_resolve_to_parent_and_ports_cannot_create_list_entries(self):
        from core.game_metadata import GameMetadata

        await self.install_public_game_read_models()
        async with self.Session() as db:
            port = CatalogueEntity(kind='game', name='Console port', attributes={'game_class':'port'})
            orphan = CatalogueEntity(kind='game', name='Unresolved port', attributes={'game_class':'port'})
            mobile = CatalogueEntity(kind='game', name='Phone port', attributes={'game_class': 'port', 'mobile_only': True})
            db.add_all([port, orphan, mobile])
            await db.flush()
            port_id, orphan_id, mobile_id = port.id, orphan.id, mobile.id
            db.add_all([
                CatalogueRelationship(source_id=port_id, target_id=self.base, relation='port', provider='igdb'),
                CatalogueRelationship(source_id=mobile_id, target_id=self.base, relation='port', provider='igdb'),
                CatalogueRelationship(source_id=self.base, target_id=port_id, relation='recommendation', provider='igdb'),
                MetadataSnapshot(provider='catalogue', kind='game_root_alias', external_id='2147483300', entity_id=self.base),
            ])
            await db.commit()
        with (
            patch.object(GameMetadata,'ensure',AsyncMock(return_value=({'primary_ready':True},False))),
            patch('core.game_background.observe_work',AsyncMock()),
        ):
            details = await self.client.get(f'/catalogue/entities/{port_id}/details')
            missing = await self.client.get(f'/catalogue/entities/{orphan_id}/details')
            compact = '?compact_redirect=true'
            target = await self.client.get(f'/catalogue/entities/{port_id}/details' + compact)
            missing_target = await self.client.get(f'/catalogue/entities/{orphan_id}/details' + compact)
            self.viewer = None
            previous_blocked = await self.client.get(f'/catalogue/entities/{port_id}/details')
            blocked = await self.client.get(f'/catalogue/entities/{port_id}/details' + compact)
            for alias in (port_id, mobile_id, 2147483300):
                public = await self.client.get(f'/catalogue/entities/{alias}/public-details')
                self.assertEqual(public.status_code, 200, public.text)
                self.assertEqual(public.json()['subject']['catalogue_id'], self.base)
                self.assertFalse(public.json()['game_bundle_redirect'])
            self.assertEqual((await self.client.get(f'/catalogue/entities/{orphan_id}/public-details')).status_code, 404)
            self.viewer = self.user
        self.assertEqual(details.status_code, 200, details.text)
        self.assertEqual(details.json()['subject']['catalogue_id'], self.base)
        self.assertNotIn(port_id, {entry['id'] for entry in details.json()['relations']})
        self.assertNotIn(port_id, {entry['id'] for entry in details.json()['similar']})
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(target.json(), {'type': 'game', 'subject': {'kind': 'game', 'catalogue_id': self.base},
                                         'game_bundle_redirect': False})
        self.assertEqual(missing_target.status_code, 404)
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json(), previous_blocked.json())

        save = await self.client.patch(f'/tracking/games/entries/{port_id}', json={'status':'planning','revision':None})
        favorite = await self.client.put(f'/tracking/games/favorites/{port_id}', json={'favorite':True})
        self.assertEqual(save.status_code, 422, save.text)
        self.assertEqual(favorite.status_code, 422, favorite.text)
        self.assertFalse((await self.client.get(f'/tracking/games/works/{port_id}')).json()['listed'])

        async with self.Session() as db:
            db.add(GameEntry(user_id=self.user.id, work_id=port_id, status='planning', revision=1))
            await db.commit()
        edit = await self.client.patch(f'/tracking/games/entries/{port_id}', json={'notes':'Existing port note','revision':1})
        self.assertEqual(edit.status_code, 200, edit.text)
        self.assertEqual(edit.json()['notes'], 'Existing port note')

    async def test_background_mapping_starts_after_the_response_session_closes(self):
        from routers import games

        async def background_read(work_id, engine):
            self.assertEqual(engine.pool.checkedout(), 0)
            async with self.Session() as db:
                self.assertIsNotNone(await db.scalar(select(GameEntry).where(
                    GameEntry.user_id == self.user.id, GameEntry.work_id == work_id)))

        with patch.object(games, 'request_game_metadata', side_effect=background_read) as metadata, \
             patch('core.game_background.observe_work', AsyncMock()):
            response = await self.client.patch(f'/tracking/games/entries/{self.base}',
                                               json={'status': 'playing', 'notes': 'Closed request session'})
        self.assertEqual(response.status_code, 200, response.text)
        metadata.assert_awaited_once()

    async def test_mobile_background_uses_igdb_without_steamgriddb_and_preserves_pin(self):
        scene='https://images.igdb.com/igdb/image/upload/t_thumb/scene.jpg'
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.base)
            work.attributes={**work.attributes,'scene_artwork':[scene],'artwork_policy_version':6}
            await db.commit()
        with patch('core.game_artwork.images',AsyncMock()) as source:
            response=await self.client.get(f'/tracking/games/works/{self.base}/background?provider=igdb&animated=true')
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['backdrop'],scene)
            self.assertEqual(response.json()['banners'],[scene])
            source.assert_not_awaited()
            pinned='https://cdn2.steamgriddb.com/hero/pinned.png'
            result=await self.client.put(f'/tracking/games/works/{self.base}/banner',json={'image':pinned})
            self.assertEqual(result.status_code,200,result.text)
            response=await self.client.get(f'/tracking/games/works/{self.base}/background?provider=igdb')
            self.assertEqual(response.json()['backdrop'],pinned)
            source.assert_not_awaited()

    async def test_personal_artwork_migration_roundtrip(self):
        migration=importlib.import_module('migrations.versions.mt076_personal_artwork')
        def migrate(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade();migration.upgrade()
        async with self.engine.begin() as connection:await connection.run_sync(migrate)
        async with self.Session() as db:
            profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==self.viewer.id))
            self.assertIsNotNone(profile)
            self.assertEqual(profile.game_banners,{})
            self.assertIsNone(profile.background_crop)

    async def test_personal_banner_is_private_sticky_and_can_be_cleared(self):
        from core.game_artwork import BANNER_ARTWORK_IDS
        path=f'/tracking/games/works/{self.base}/banner'
        background=f'/tracking/games/works/{self.base}/background'
        url='https://cdn2.steamgriddb.com/hero/pinned.png'
        result=await self.client.put(path,json={'image':url})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json(), {'pinned_banner': url})
        artwork_id = 'steamgriddb.hero:99'
        with patch('core.game_artwork.images', AsyncMock(return_value=([{'url': url, 'id': 99}], {'state': 'ready'}))):
            data = (await self.client.get(background)).json()
            self.assertEqual(data['pinned_banner'], url)
            self.assertEqual(data['backdrop'], url)
            self.assertEqual(data['banner_artwork_ids'], {url: artwork_id})
            result = await self.client.put(path, json={'image': url, 'artwork_id': artwork_id})
            self.assertEqual(result.json(), {'pinned_banner': url, 'pinned_banner_artwork_id': artwork_id})
            await self.client.put(path, json={'image': url})
            pinned = await self.client.get(background)
            self.assertEqual(pinned.headers['Cache-Control'], 'private, no-store')
            self.assertEqual(pinned.json()['pinned_banner_artwork_id'], artwork_id)
        async with self.Session() as db:
            profiles=list(await db.scalars(select(UserProfileData)))
            self.assertFalse(any((p.game_banners or {}).get(str(self.base)) for p in profiles if p.user_id!=self.viewer.id))
            owner = next(p for p in profiles if p.user_id == self.viewer.id)
            self.assertEqual(owner.game_banners, {str(self.base): url,
                BANNER_ARTWORK_IDS: {str(self.base): {'url': url, 'id': artwork_id}}})
            # An older application revision can still change the scalar URL.
            legacy_url = 'https://example.test/other-banner.jpg'
            owner.game_banners = {**owner.game_banners, str(self.base): legacy_url}
            await db.commit()
        with patch('core.game_artwork.images', AsyncMock(return_value=([], {'state': 'ready'}))):
            legacy = (await self.client.get(background)).json()
        self.assertEqual(legacy['pinned_banner'], legacy_url)
        self.assertNotIn('pinned_banner_artwork_id', legacy)
        self.assertEqual((await self.client.put(path,json={'image':'javascript:bad'})).status_code,422)
        self.assertEqual((await self.client.put(path,json={'image':url,'artwork_id':'igdb.image:other'})).status_code,422)
        self.assertEqual((await self.client.put(path,json={'image':None})).status_code,200)
        async with self.Session() as db:
            profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==self.viewer.id))
            self.assertEqual(profile.game_banners, {})
        self.viewer=None
        self.assertEqual((await self.client.put(path,json={'image':url})).status_code,401)

    async def test_background_crop_validation_and_persistence(self):
        result=await self.client.put('/profile/me/background',json={'image':'https://cdn2.steamgriddb.com/hero/abc.png',
            'crop':{'x':20,'y':75,'zoom':1.4}})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['background_crop'],{'x':20,'y':75,'zoom':1.4})
        self.assertEqual((await self.client.patch('/profile/me',json={'background_crop':{'zoom':9}})).status_code,422)
        result=await self.client.patch('/profile/me',json={'background_url':None})
        self.assertEqual(result.status_code,200,result.text)
        self.assertIsNone(result.json()['background_crop'])

    async def test_artwork_changes_invalidate_only_affected_game_details(self):
        from core import game_public_detail, game_read_model, read_models

        await self.install_public_game_read_models()
        async with self.Session() as db, db.begin():
            work = await db.get(CatalogueEntity, self.base)
            for field, value in (("artwork", ["scene"]), ("steamgriddb_hero", {"image": "hero"})):
                keys = [game_read_model.key(self.base), game_public_detail.key(self.base)]
                other = game_public_detail.key(self.dlc)
                for key in [*keys, other]:
                    source = read_models.Source("game_display", int(key.identity))
                    expected = await read_models.observe_sources(db, [source])
                    self.assertTrue(await read_models.publish(db, key, expected, {"image": "old"}))
                work.attributes = {**work.attributes, field: value}
                await db.flush()
                for key in keys:
                    self.assertTrue((await read_models.read_document(db, key)).stale)
                self.assertFalse((await read_models.read_document(db, other)).stale)

    async def test_steamgriddb_cache_reuses_results_and_keeps_selected_artwork(self):
        from core import game_artwork
        from core.media_details import primary_details
        from types import SimpleNamespace
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.base)
            db.add(CatalogueIdentity(entity_id=work.id,namespace='steam.app',external_id='1578650',source='igdb'))
            work.attributes={**work.attributes,'backdrop_path':'https://example.test/selected.jpg','steam_primary_app_id':'1578650'}
            work.protected_fields=['attributes.backdrop_path']
            await db.commit()
            http=SimpleNamespace(request=AsyncMock(return_value={'success':True,'data':[asset()]}))
            with patch.object(game_artwork.settings,'steamgriddb_api_key','fake'):
                first,state=await game_artwork.images(db,work,'heroes',http=http)
                second,_=await game_artwork.images(db,work,'heroes',http=http)
            self.assertEqual(first,second);self.assertEqual(state['state'],'ready')
            self.assertEqual(http.request.await_count,1)
            self.assertEqual(primary_details(work)['backdrop'],'https://example.test/selected.jpg')
            self.assertEqual(work.attributes['steamgriddb_hero']['image'],asset()['url'])
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.base)
            with patch.object(game_artwork.settings,'steamgriddb_api_key','fake'):
                self.assertEqual((await game_artwork.images(db,work,'heroes',http=http))[0],first)
            self.assertEqual(http.request.await_count,1)

    async def test_animation_acquisition_prepares_overview_without_fetching_static(self):
        from core import game_artwork
        from sqlalchemy import event

        work_id = self.base
        background = f'/tracking/games/works/{work_id}/background'
        cover = asset(99)
        initial = {'scene_artwork': ['https://images.igdb.com/igdb/image/upload/t_thumb/scene.jpg'],
            'steam_primary_app_id': '1578650'}
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, work_id)
            work.attributes = {**work.attributes, **initial}
            db.add(CatalogueIdentity(entity_id=work_id, namespace='steam.app', external_id='1578650', source='igdb'))
        source = AsyncMock(return_value={'success': True, 'data': [cover]})
        async def projection():
            async with self.Session() as db:
                work = await db.get(CatalogueEntity, work_id)
                identities = (await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==work_id))).all()
                return game_artwork.animation_overview(work, identities)
        self.assertNotIn('animation', await projection())
        statements = []
        def capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)
        with patch.object(game_artwork.settings, 'steamgriddb_api_key', 'fixture'), patch.object(game_artwork.ProviderHTTP, 'request', source):
            chosen = (await self.client.get(background, params={'animated': 'true'})).raise_for_status().json()
            self.assertEqual(chosen['backdrop'], cover['url'])
            self.assertEqual((await projection())['animation'], cover['url'])
            self.assertEqual(source.await_count, 1)
            self.assertEqual(source.call_args.kwargs['params']['types'], 'animated')
            event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
            try:
                await self.client.get(background, params={'animated': 'true'})
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
            self.assertEqual(source.await_count, 1)
            self.assertFalse(any(query.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for query in statements))
            async with self.Session.begin() as db:
                work = await db.get(CatalogueEntity, work_id)
                work.game_refresh_observations = {}
            async with self.Session.begin() as locked:
                await locked.get(CatalogueEntity, work_id, with_for_update=True)
                still_available = (await self.client.get(background, params={'animated': 'true'})).raise_for_status().json()
                self.assertEqual(still_available['backdrop'], cover['url'])
                self.assertNotIn('animation', await projection())
            self.assertEqual(source.await_count, 1)
            async with self.Session.begin() as db:
                work = await db.get(CatalogueEntity, work_id)
                self.assertNotIn('steamgriddb_hero', work.attributes)
                work.attributes = {**work.attributes, 'steam_primary_app_id': '1578651'}
                db.add(CatalogueIdentity(entity_id=work_id, namespace='steam.app', external_id='1578651', source='igdb'))
            self.assertNotIn('animation', await projection())
            source.return_value = {'success': True, 'data': []}
            empty = (await self.client.get(background, params={'animated': 'true'})).raise_for_status().json()
            self.assertEqual(empty['background_status']['state'], 'ready')
            self.assertIsNone((await projection())['animation'])

    async def test_steamgriddb_failure_preserves_stale_artwork_and_cools_down(self):
        from core import game_artwork
        from core.catalogue_providers import ProviderError
        from types import SimpleNamespace
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.base)
            db.add(CatalogueIdentity(entity_id=work.id,namespace='steam.app',external_id='1578650',source='igdb'))
            work.attributes={**work.attributes,'steam_primary_app_id':'1578650'}
            values=game_artwork.candidates([asset()],'heroes')
            db.add(MetadataSnapshot(provider='steamgriddb',kind='game_art_heroes',external_id=f'v1:{game_artwork.VERSION}:1578650',
                payload={'images':values},fetched_at=game_artwork.now()-timedelta(days=800),
                error_code='unavailable',expires_at=datetime(2020,1,1)))
            await db.commit()
            http=SimpleNamespace(request=AsyncMock(side_effect=ProviderError('unavailable')))
            with patch.object(game_artwork.settings,'steamgriddb_api_key','fake'):
                rows,state=await game_artwork.images(db,work,'heroes',http=http)
                again,_=await game_artwork.images(db,work,'heroes',http=http)
            self.assertEqual(rows,values);self.assertEqual(again,values)
            self.assertEqual(state['state'],'deferred');self.assertEqual(http.request.await_count,1)

    async def test_steamgriddb_legacy_cache_uses_the_games_release_age(self):
        from core import game_artwork
        from types import SimpleNamespace

        async with self.Session() as db:
            work = await db.get(CatalogueEntity, self.base)
            work.attributes = {**work.attributes, 'release_date': '1998-11-08', 'steam_primary_app_id': '1578650'}
            db.add(CatalogueIdentity(entity_id=work.id, namespace='steam.app', external_id='1578650', source='igdb'))
            values = game_artwork.candidates([asset()], 'heroes')
            db.add(MetadataSnapshot(provider='steamgriddb', kind='game_art_heroes',
                external_id=f'v1:{game_artwork.VERSION}:1578650', payload={'images': values},
                fetched_at=game_artwork.now()-timedelta(days=40), expires_at=game_artwork.now()-timedelta(days=26)))
            await db.commit()
            http = SimpleNamespace(request=AsyncMock())
            with patch.object(game_artwork.settings, 'steamgriddb_api_key', 'fake'):
                rows, state = await game_artwork.images(db, work, 'heroes', http=http)
                self.assertEqual(game_artwork.background_status(work)['state'], 'ready')
            self.assertEqual(rows, values)
            self.assertEqual(state['state'], 'ready')
            with patch.object(game_artwork.settings, 'steamgriddb_api_key', ''):
                cached, _ = await game_artwork.images(db, work, 'heroes', http=http)
                self.assertEqual(cached, values)
            http.request.assert_not_awaited()

    async def test_game_artwork_routes_keep_posters_lazy_and_require_access(self):
        from core import game_artwork
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.base)
            work.image_url='https://example.test/original.jpg'
            work.attributes={**work.attributes,'steam_primary_app_id':'10'}
            await db.commit()
        rows=game_artwork.candidates([asset()],'heroes')
        with patch.object(game_artwork.settings,'steamgriddb_api_key','fake'),patch.object(
                game_artwork,'retrieve',AsyncMock(return_value=rows)) as source:
            background=await self.client.get(f'/tracking/games/works/{self.base}/background')
            self.assertEqual(background.status_code,200,background.text)
            self.assertEqual(background.json()['backdrop'],asset()['url'])
            self.assertEqual([call.args[2] for call in source.await_args_list],['heroes'])
            posters=await self.client.get(f'/tracking/games/works/{self.base}/images')
            self.assertEqual(posters.status_code,200,posters.text)
            self.assertEqual(posters.json()['posters'],['https://example.test/original.jpg',asset()['url']])
            self.assertEqual([call.args[2] for call in source.await_args_list],['heroes','grids'])
            self.viewer=None
            self.assertEqual((await self.client.get(f'/tracking/games/works/{self.base}/images')).status_code,401)

    async def test_person_caption_poll_is_bounded_identity_scoped_and_authenticated(self):
        from models.catalogue import CatalogueCredit
        async with self.Session() as db:
            person=CatalogueEntity(kind='person',name='Same name')
            namesake=CatalogueEntity(kind='person',name='Same name')
            db.add_all([person,namesake]);await db.flush()
            db.add(CatalogueIdentity(entity_id=person.id,namespace='imdb.person',external_id='nm123',source='imdb'))
            for actor,label in ((person,'Correct role'),(namesake,'Other identity')):
                db.add(CatalogueCredit(work_id=self.base,contributor_id=actor.id,provider='imdb',
                    source_key=str(actor.id),scope='person',role='actor',character_label=label,attributes={}))
            await db.commit()
        path='/tracking/games/people/nm123/imdb'
        response=await self.client.get(path,params={'work_id':[self.base,self.pack]})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['roles'],[{'id':self.base,'roles':['Actor'],'characters':['Correct role']}])
        self.assertNotIn('Other identity',response.text)
        self.assertEqual((await self.client.get(path,params={'work_id':[self.base]*101})).status_code,422)
        self.assertEqual((await self.client.get(path,params={'work_id':0})).status_code,422)
        self.viewer=None
        self.assertEqual((await self.client.get(path,params={'work_id':self.base})).status_code,401)

    async def asyncSetUp(self):
        if not (':55449/catalogue_test' in URL or '/anylist_test' in URL):
            raise RuntimeError('Refusing non-disposable games database')
        self.addAsyncCleanup(self.cleanup)

        def _apply_games_schema(conn, schema_name):
            conn.execute(text(f'SET LOCAL search_path TO "{schema_name}"'))
            Base.metadata.create_all(conn, tables=[t for t in Base.metadata.sorted_tables if not t.name.startswith('game_')])
            for name in ('show_games', 'show_movies_series', 'show_game_achievements',
                         'game_release_dates', 'game_releases', 'game_dlc_announcements'):
                conn.execute(text(f'ALTER TABLE tracking_preferences DROP COLUMN {name}'))
            with Operations.context(MigrationContext.configure(conn)):
                importlib.import_module('migrations.versions.mt058_games_tracking').upgrade()
                importlib.import_module('migrations.versions.mt059_game_favorite_order').upgrade()
                importlib.import_module('migrations.versions.mt066_game_statistics').upgrade()
                importlib.import_module('migrations.versions.mt069_game_achievement_catalogue').upgrade()
                importlib.import_module('migrations.versions.mt070_game_mapping_index').upgrade()
                importlib.import_module('migrations.versions.mt071_achievement_order').upgrade()
                importlib.import_module('migrations.versions.mt072_achievement_groups').upgrade()
                importlib.import_module('migrations.versions.mt158_achievement_group_order').upgrade()
                importlib.import_module('migrations.versions.mt072_game_update_credits').upgrade()
                importlib.import_module('migrations.versions.mt073_game_episode_credits').upgrade()
                importlib.import_module('migrations.versions.mt080_game_background_runner').upgrade()
                importlib.import_module("migrations.versions.mt081_game_statistics_totals").upgrade()
                importlib.import_module("migrations.versions.mt086_game_categories").upgrade()
                importlib.import_module("migrations.versions.mt093_playable_bundles").upgrade()
                importlib.import_module("migrations.versions.mt161_game_release_notifications").upgrade()

        async def _seed_games_rows(session_factory):
            async with session_factory() as db:
                user = User(username='player', email='player@example.test', api_key='player-key', games_access=True)
                other = User(username='other', email='other@example.test', api_key='other-key', games_access=True)
                base = CatalogueEntity(kind='game', name='Elden fixture', attributes={'game_class': 'game',
                    'achievement_catalogue': {'status': 'complete', 'total': 3, 'definitions_complete': True}})
                child = CatalogueEntity(kind='game', name='Expansion fixture', attributes={'game_class': 'expansion'})
                dlc = CatalogueEntity(kind='game', name='Playable DLC', attributes={'game_class': 'dlc'})
                pack = CatalogueEntity(kind='game', name='Weapon pack', attributes={'game_class': 'pack'})
                unknown = CatalogueEntity(kind='game', name='No Steam fixture', attributes={'game_class': 'game'})
                db.add_all([user, other, base, child, dlc, pack, unknown,
                            GlobalSettings(id=1, enable_logged_out_navigation=True)])
                await db.flush()
                db.add_all([UserProfileData(user_id=u.id, privacy_level=PrivacyLevel.public) for u in (user, other)])
                db.add(CatalogueIdentity(entity_id=base.id, namespace='steam.app', external_id='1245620', source='igdb'))
                db.add_all([CatalogueRelationship(source_id=c.id, target_id=base.id, relation=r, provider='igdb')
                            for c, r in ((child, 'expansion'), (dlc, 'dlc'))])
                await db.flush()
                db.add_all([GameAchievement(work_id=base.id, app_id='1245620', api_name=f'A{i}', name=f'Achievement {i}') for i in range(3)])
                await db.commit()
                achievement_ids = list((await db.scalars(select(GameAchievement.id).order_by(GameAchievement.id))).all())
                return {
                    'user_id': user.id,
                    'other_id': other.id,
                    'base': base.id,
                    'child': child.id,
                    'dlc': dlc.id,
                    'pack': pack.id,
                    'unknown': unknown.id,
                    'achievement_ids': achievement_ids,
                }

        async def _build_games_template(tpl_engine, _meta):
            async with tpl_engine.begin() as conn:
                await conn.run_sync(lambda sync_conn: _apply_games_schema(sync_conn, 'games_test'))
            tpl_session = async_sessionmaker(tpl_engine, expire_on_commit=False)
            return await _seed_games_rows(tpl_session)

        tpl_db, tpl_meta = await pg_template_cache.ensure_template(
            URL, 'games_base', 'games_test', _build_games_template
        )
        if tpl_db is not None:
            self.schema = 'games_test'
            self.admin = None
            self._cloned_db, self.database_url = await pg_template_cache.clone_from_template(
                URL, tpl_db, 'games'
            )
            self.engine = create_async_engine(
                self.database_url,
                connect_args={'server_settings': {'search_path': f'{self.schema},public'}},
            )
            self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
            meta = tpl_meta
        else:
            self._cloned_db = None
            self.database_url = URL
            self.schema = 'games_test_' + uuid.uuid4().hex
            self.admin = create_async_engine(URL)
            async with self.admin.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            self.engine = create_async_engine(URL, connect_args={'server_settings': {'search_path': f'{self.schema},public'}})
            async with self.engine.begin() as conn:
                await conn.run_sync(lambda sync_conn: _apply_games_schema(sync_conn, self.schema))
            self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
            meta = await _seed_games_rows(self.Session)

        async with self.Session() as db:
            user = await db.get(User, meta['user_id'])
            other = await db.get(User, meta['other_id'])
        self.user, self.other = user, other
        self.base = meta['base']
        self.child = meta['child']
        self.dlc = meta['dlc']
        self.pack = meta['pack']
        self.unknown = meta['unknown']
        self.achievement_ids = list(meta['achievement_ids'])
        self.viewer = user
        app = FastAPI()
        app.include_router(router)
        app.include_router(preferences_router, prefix='/tracking')
        app.include_router(catalogue_router)
        app.include_router(profile_router, prefix='/profile')

        async def database():
            async with self.Session() as db:
                yield db

        def authenticated():
            if not self.viewer:
                raise HTTPException(401, 'Sign in')
            return self.viewer

        app.dependency_overrides[get_db] = database
        for dep in (get_current_user, get_current_user_or_api_key, get_tracking_write_user):
            app.dependency_overrides[dep] = authenticated
        app.dependency_overrides[get_optional_user] = lambda: self.viewer
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')

    async def cleanup(self):
        if hasattr(self, 'client'):
            await self.client.aclose()
        if hasattr(self, 'engine'):
            await self.engine.dispose()
        if getattr(self, '_cloned_db', None):
            await pg_template_cache.drop_cloned_database(URL, self._cloned_db)
            self._cloned_db = None
        elif getattr(self, 'admin', None) is not None:
            async with self.admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
            await self.admin.dispose()

    async def save(self, work_id=None, **body):
        response = await self.client.patch(f'/tracking/games/entries/{work_id or self.base}', json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_public_game_source_cache_coalesces_and_preserves_bounded_last_good_with_durable_retry(self):
        from core import game_source_cache
        from core.catalogue_providers import ProviderError
        cache=game_source_cache.GameSourceCache(self.Session)
        loader=AsyncMock(return_value={'rows':[]})
        results=await asyncio.gather(*(cache.get('steam','game_browse_ranks','fixture',loader) for _ in range(3)))
        self.assertEqual(loader.await_count,1)
        self.assertEqual(results[0]['data'],{'rows':[]})
        self.assertFalse(results[0]['stale'])
        self.assertEqual(await cache.peek('steam','game_browse_ranks','fixture',max_age=timedelta(hours=2)),{'rows':[]})
        async with self.Session() as db:
            row=await db.scalar(cache.query('steam','game_browse_ranks','fixture'))
            row.expires_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(seconds=1)
            await db.commit()
        failed=AsyncMock(side_effect=ProviderError('unavailable'))
        prior=await cache.get('steam','game_browse_ranks','fixture',failed)
        self.assertTrue(prior['stale']);self.assertEqual(prior['data'],{'rows':[]})
        await asyncio.gather(*list(game_source_cache._flights.values()),return_exceptions=True)
        again=await cache.get('steam','game_browse_ranks','fixture',failed)
        self.assertEqual(again['error'],'unavailable');self.assertEqual(failed.await_count,1)
        async with self.Session() as db:
            row=await db.scalar(cache.query('steam','game_browse_ranks','fixture'))
            self.assertEqual(row.attempts,1)
            self.assertEqual(row.payload,{'rows':[]})
            row.fetched_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(days=10)
            db.add(MetadataSnapshot(provider='steam',kind='game_browse_ranks',external_id=f'{game_source_cache.SCHEMA_VERSION}:held',
                lease_token='another-worker',lease_until=datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(minutes=1)))
            await db.commit()
        with self.assertRaisesRegex(ProviderError,'cursor_expired'):
            await cache.peek('steam','game_browse_ranks','fixture',max_age=timedelta(hours=2))
        with self.assertRaisesRegex(ProviderError,'retry_pending'):
            await cache.get('steam','game_browse_ranks','fixture',failed)
        with self.assertRaisesRegex(ProviderError,'refreshing'):
            await cache.get('steam','game_browse_ranks','held',failed)
        self.assertEqual(failed.await_count,1)
        limited=game_source_cache.GameSourceCache(self.Session,max_records=2)
        async with self.Session() as db:
            db.add(MetadataSnapshot(provider='steam',kind='legacy_metadata',external_id='retained'))
            await db.commit()
        for index in range(4):
            await limited.get('steam','game_cache_capacity',str(index),loader)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(MetadataSnapshot).where(
                MetadataSnapshot.provider=='steam',MetadataSnapshot.kind=='game_cache_capacity')),2)
            self.assertIsNotNone(await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind=='legacy_metadata')))

    async def test_game_critic_bridge_and_scores_use_actual_snapshot_schema_and_reuse_warm_evidence(self):
        from core.game_browse_sources import GameBrowseSources
        from core.catalogue_providers import ProviderError
        source=GameBrowseSources(self.Session)
        binding={key:{'value':value} for key,value in {'key':'fixture-game','item':'http://www.wikidata.org/entity/Q1','slug':'game-10','id':'10'}.items()}
        source.request=AsyncMock(side_effect=[{'results':{'bindings':[binding]}},
            {'id':50,'slug':'fixture-game','released':'2024-01-01','metacritic':90}])
        rows=[{'igdb_id':10,'igdb_slug':'game-10','year':'2024'}]
        self.assertEqual(await source.critic_scores(rows),{10:90})
        self.assertEqual(await source.critic_scores(rows),{10:90})
        self.assertEqual(source.request.await_count,2)
        with self.assertRaisesRegex(ProviderError,'invalid_request'):
            await source.cache.get('wikidata','game_'+('x'*25),'invalid',AsyncMock())

    async def test_game_browse_projects_only_displayed_private_state_and_shared_public_pages(self):
        from core import game_browse
        from core.catalogue_providers import ProviderError
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.base,namespace='igdb.game',external_id='119133',source='igdb'))
            await db.commit()
        await self.save(status='playing',score=8,notes='Private note',total_seconds=12345)
        page={'rows':[{'igdb_id':119133,'type':'game','title':'Base','identity_evidence':{'private':'no'},'platform_ids':[]},
            {'igdb_id':999,'type':'game','title':'Remote'}],'has_more':False,'cursor':None,'partial':False}
        service=game_browse.GameBrowse()
        service.page=AsyncMock(return_value=page)
        with patch.object(game_browse,'GameBrowse',return_value=service),patch.object(game_browse,'filters',AsyncMock(return_value={})):
            own=await self.client.get('/tracking/games/browse')
            self.assertEqual(own.status_code,200,own.text)
            self.assertEqual([(r['id'],r['list_status'],r['score']) for r in own.json()['results']],[(self.base,'playing',8),(None,None,None)])
            for excluded in ['Private note','total_seconds','entry','identity_evidence','platform_ids']:
                self.assertNotIn(excluded,own.text)
            self.viewer=self.other
            other=await self.client.get('/tracking/games/browse')
            self.assertIsNone(other.json()['results'][0]['list_status'])
            self.viewer=None
            anonymous=await self.client.get('/tracking/games/browse')
            self.assertEqual(anonymous.status_code,200,anonymous.text)
            self.assertEqual(anonymous.json(),other.json())
            async with self.Session() as db:
                global_settings=await db.get(GlobalSettings,1);global_settings.enable_logged_out_navigation=False;await db.commit()
            self.assertEqual((await self.client.get('/tracking/games/browse')).status_code,401)
            self.viewer=self.user
            for error,status in [('cursor_expired',409),('invalid_cursor',422),('unavailable',503)]:
                service.page.side_effect=ProviderError(error)
                self.assertEqual((await self.client.get('/tracking/games/browse')).status_code,status)

    async def test_game_search_maps_identities_without_creating_entries_and_resolution_rechecks_type(self):
        from core import game_discovery,game_metadata
        from core.catalogue_providers import ProviderError
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id='119133', source='igdb'))
            await db.commit()
        candidates = [dict(external_id='119133', name='Base', game_class='game'),
                      dict(external_id='240009', name='Erdtree', game_class='expansion')]
        with patch.object(game_discovery, 'candidates', AsyncMock(return_value=candidates)):
            result = await self.client.get('/tracking/games/search?q=Elden')
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([(row['id'], row['igdb_id']) for row in result.json()['results']], [(self.base, 119133), (None, 240009)])
        with patch.object(game_metadata.GameMetadata, 'resolve', AsyncMock(return_value=self.base)) as resolve:
            result = await self.client.post('/tracking/games/resolve/900')
            self.assertEqual(result.json(), {'id': self.base})
            self.assertEqual(resolve.call_args.args[-1], '900')
        self.assertFalse((await self.client.get(f'/tracking/games/works/{self.base}')).json()['listed'])
        with patch.object(game_metadata.GameMetadata, 'resolve', AsyncMock(return_value=self.pack)):
            self.assertEqual((await self.client.post('/tracking/games/resolve/901')).status_code, 422)
        with patch.object(game_metadata.GameMetadata, 'resolve', AsyncMock(side_effect=ProviderError('not_configured'))):
            self.assertEqual((await self.client.post('/tracking/games/resolve/902')).status_code, 503)
        self.assertEqual((await self.client.get('/tracking/games/search?q=%20%20')).status_code, 422)
        self.viewer = None
        with patch.object(game_metadata.GameMetadata,'resolve',AsyncMock(return_value=self.base)) as resolve:
            self.assertEqual((await self.client.post('/tracking/games/resolve/900')).json(),{'id':self.base})
            self.assertFalse(resolve.call_args.kwargs['prepare_cast'])
            async with self.Session() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(GameEntry)),0)
                global_settings=await db.get(GlobalSettings,1)
                global_settings.enable_logged_out_navigation=False
                await db.commit()
            self.assertEqual((await self.client.post('/tracking/games/resolve/900')).status_code,401)
            self.assertEqual(resolve.await_count,1)

    async def test_completion_snapshot_cumulative_time_replays_and_unknown_dates(self):
        row = await self.save(status='completed', total_seconds=36000, replay_count=3)
        self.assertEqual(row['finish_date'], date.today().isoformat())
        self.assertEqual(row['completion_seconds'], 36000)
        self.assertTrue(row['completion_comparison_eligible'])
        updated = await self.save(revision=row['revision'], total_seconds=90000, replay_count=7)
        self.assertEqual(updated['status'], 'completed')
        self.assertEqual(updated['completion_seconds'], 36000)
        invalid = await self.save(revision=updated['revision'], total_seconds=100)
        self.assertEqual(invalid['completion_seconds'], 36000)
        self.assertFalse(invalid['completion_comparison_eligible'])
        historical = await self.save(self.unknown, status='completed', finish_date=None, total_seconds=8000)
        self.assertIsNone(historical['finish_date'])
        self.assertIsNone(historical['completion_seconds'])
        self.assertEqual(historical['total_seconds'], 7920)
        known = await self.save(self.unknown, revision=historical['revision'], completion_seconds=7000)
        self.assertFalse(known['completion_comparison_eligible'])
        changed = await self.save(self.unknown, revision=known['revision'], status='playing')
        self.assertEqual(changed['completion_seconds'], 6840)
        refused = await self.client.patch(f'/tracking/games/entries/{self.unknown}', json={
            'revision': changed['revision'], 'completion_seconds': 9000})
        self.assertEqual(refused.status_code, 422)

    async def test_game_time_migration_rounds_legacy_values_once(self):
        async with self.Session() as db:
            db.add(GameEntry(user_id=self.user.id, work_id=self.base, total_seconds=4140, completion_seconds=4139))
            db.add(GameEntry(user_id=self.user.id, work_id=self.unknown, total_seconds=None, completion_seconds=0))
            await db.commit()
        migration = importlib.import_module('migrations.versions.mt102_game_time_tenths')

        def migrate(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()

        async with self.engine.begin() as connection:
            await connection.run_sync(migrate)
        async with self.Session() as db:
            rows = {row.work_id: row for row in await db.scalars(select(GameEntry).where(GameEntry.user_id == self.user.id))}
            self.assertEqual((rows[self.base].total_seconds, rows[self.base].completion_seconds, rows[self.base].revision),
                             (4320, 3960, 2))
            self.assertEqual((rows[self.unknown].total_seconds, rows[self.unknown].completion_seconds, rows[self.unknown].revision),
                             (None, 0, 1))

    async def test_first_completion_prefills_empty_total_and_stale_edits_rejected(self):
        row = await self.save(status='completed', completion_seconds=0)
        self.assertEqual(row['total_seconds'], 0)
        self.assertEqual(row['completion_seconds'], 0)
        stale = await self.client.patch(f'/tracking/games/entries/{self.base}', json={'revision': 10, 'score': 9})
        self.assertEqual(stale.status_code, 409)
        missing = await self.client.patch(f'/tracking/games/entries/{self.base}', json={'score': 9})
        self.assertEqual(missing.status_code, 409)

    async def test_correcting_known_first_time_preserves_explicitly_unknown_total(self):
        row=await self.save(status='completed',completion_seconds=36000)
        row=await self.save(revision=row['revision'],total_seconds=None)
        self.assertIsNone(row['total_seconds']);self.assertEqual(row['completion_seconds'],36000)
        row=await self.save(revision=row['revision'],completion_seconds=28800)
        self.assertIsNone(row['total_seconds']);self.assertEqual(row['completion_seconds'],28800)

    async def test_unknown_first_completion_survives_status_round_trip_and_later_total(self):
        row=await self.save(status='completed',completion_seconds=None,total_seconds=36000)
        self.assertEqual(row['completion_source'],'unknown')
        row=await self.save(revision=row['revision'],status='playing',total_seconds=72000)
        row=await self.save(revision=row['revision'],status='completed')
        self.assertIsNone(row['completion_seconds']);self.assertEqual(row['total_seconds'],72000)
        self.assertEqual(row['completion_source'],'unknown')
        row=await self.save(revision=row['revision'],completion_seconds=18000)
        self.assertEqual(row['completion_seconds'],18000);self.assertEqual(row['total_seconds'],72000)

    async def test_favorite_does_not_require_membership_and_editor_save_is_atomic(self):
        favorite = await self.client.put(f'/tracking/games/favorites/{self.base}', json={'favorite': True})
        self.assertEqual(favorite.status_code, 200, favorite.text)
        self.assertFalse(favorite.json()['listed'])
        self.assertTrue(favorite.json()['favorite'])
        row = await self.save(status='playing', favorite=False)
        self.assertFalse(row['favorite'])
        row = await self.save(revision=row['revision'], favorite=True, score=8)
        self.assertTrue(row['favorite'])
        self.assertEqual(row['score'], 8)
        await self.client.delete(f'/tracking/games/entries/{self.base}?revision={row["revision"]}&confirmed=true')
        state = (await self.client.get(f'/tracking/games/works/{self.base}')).json()
        self.assertFalse(state['favorite'])
        self.assertFalse(state['listed'])

    async def test_expansion_requires_base_and_retains_unlisted_private_state(self):
        path = f'/tracking/games/children/{self.child}'
        blocked = await self.client.patch(path, json={'status': 'completed'})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()['detail']['code'], 'base_game_required')
        empty = await self.client.get('/tracking/games/users/player/list')
        self.assertEqual(empty.json()['total'], 0)
        base = await self.save(status='playing', score=7)
        child = await self.client.patch(path, json={'status': 'completed', 'score': 9})
        self.assertEqual(child.status_code, 200, child.text)
        self.assertTrue(child.json()['listed'])
        self.assertIsNone(child.json()['total_seconds'])
        rows = (await self.client.get('/tracking/games/users/player/list?sort=score')).json()
        self.assertEqual([r['score'] for r in rows['results']], [9, 7])
        removed = await self.client.delete(f'/tracking/games/entries/{self.base}?revision={base["revision"]}&confirmed=true')
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual((await self.client.get('/tracking/games/users/player/list')).json()['total'], 0)
        retained = (await self.client.get(f'/tracking/games/works/{self.child}')).json()
        self.assertEqual(retained['score'], 9)
        self.assertFalse(retained['listed'])
        await self.save(status='planning')
        self.assertEqual((await self.client.get('/tracking/games/users/player/list')).json()['total'], 1)
        restored = await self.client.patch(path, json={'revision': retained['revision']})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()['score'], 9)
        self.assertEqual(restored.json()['status'], 'completed')

    async def test_child_cannot_write_hours_or_change_parent_rating(self):
        row = await self.save(score=6)
        bad = await self.client.patch(f'/tracking/games/children/{self.child}', json={'total_seconds': 100})
        self.assertEqual(bad.status_code, 422)
        dlc = await self.client.patch(f'/tracking/games/children/{self.dlc}?listed=false', json={'status': 'completed', 'score': 10})
        self.assertEqual(dlc.status_code, 200, dlc.text)
        self.assertFalse(dlc.json()['listed'])
        self.assertEqual((await self.client.get(f'/tracking/games/works/{self.base}')).json()['score'], row['score'])
        for work_id in (self.child, self.dlc, self.pack):
            bad = await self.client.patch(f'/tracking/games/entries/{work_id}', json={})
            self.assertEqual(bad.status_code, 422)

    async def test_grouped_achievement_pages_and_global_view(self):
        from core.game_achievements import apply_groups
        async with self.Session() as db:
            rows = list(await db.scalars(select(GameAchievement).order_by(GameAchievement.id)))
            for row, rate in zip(rows, (10, 90, 50)):
                row.global_percentage = rate
            db.add(GameAchievement(work_id=self.base, app_id='1245620', api_name='A3', name='Fourth'))
            await db.flush()
            await apply_groups(db, self.base, '1245620', [
                dict(id='7', name='First', order=1, members=['A2']),
                dict(id='3', name='Second', order=2, members=['A1'])])
            await db.commit()
        path = f'/tracking/games/works/{self.base}/achievements'
        async def page(**params):
            response = await self.client.get(path, params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()
        first = await page(grouped=True, limit=1)
        self.assertTrue(first['has_groups'])
        self.assertEqual(first['groups'], [
            dict(id='base', name='Base Game', order=0, total=2),
            dict(id='7', name='First', order=1, total=1),
            dict(id='3', name='Second', order=2, total=1)])
        rest = await page(grouped=True, offset=1)
        self.assertEqual([r['api_name'] for r in first['results']+rest['results']], ['A0','A3','A2','A1'])
        merged = await page(grouped=False)
        self.assertEqual(merged['groups'], first['groups'])
        self.assertEqual([r['api_name'] for r in merged['results']], ['A1','A2','A0','A3'])
        async with self.Session() as db:
            await apply_groups(db, self.base, '1245620', [])
            await db.commit()
        self.assertFalse((await page(grouped=True))['has_groups'])

    async def test_optional_achievements_unknown_explicit_zero_and_mode_switch_evidence(self):
        row = await self.save()
        self.assertIsNone(row['achievements']['percentage'])
        row = await self.save(revision=row['revision'], achievement_mode='targeted', expected_achievement_total=3,
                              unlocked_ids=self.achievement_ids[:2])
        self.assertEqual(row['achievements']['count'], 2)
        response = await self.client.patch(f'/tracking/games/entries/{self.base}', json={
            'revision': row['revision'], 'achievement_mode': 'count', 'achievement_count': 1, 'expected_achievement_total': 3})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['detail']['code'], 'confirm_simplified_tracking')
        row = await self.save(revision=row['revision'], achievement_mode='count', achievement_count=0,
                              expected_achievement_total=3, confirm_simplified=True)
        self.assertEqual(row['achievements']['percentage'], 0)
        self.assertEqual(row['achievements']['exact_count'], 2)
        exact = (await self.client.get(f'/tracking/games/works/{self.base}/achievements')).json()
        self.assertEqual(sum(a['unlocked'] for a in exact['results']), 2)
        row = await self.save(revision=row['revision'], achievement_mode='targeted', expected_achievement_total=3)
        self.assertEqual(row['achievements']['count'], 2)
        unknown = await self.save(self.unknown, achievement_mode='percentage', achievement_percentage=0)
        self.assertEqual(unknown['achievements']['percentage'], 0)
        self.assertIsNone(unknown['achievements']['count'])
        count = await self.client.patch(f'/tracking/games/entries/{self.unknown}', json={
            'revision': unknown['revision'], 'achievement_mode': 'count', 'achievement_count': 1})
        self.assertEqual(count.status_code,200,count.text)
        self.assertEqual(count.json()['achievements']['count'],1)
        self.assertIsNone(count.json()['achievements']['total']);self.assertIsNone(count.json()['achievements']['percentage'])
        self.assertEqual(count.json()['achievements']['exact_count'],0)
        unknown=await self.save(self.unknown,revision=count.json()['revision'],achievement_mode='count',achievement_count=0)
        self.assertEqual(unknown['achievements']['count'],0);self.assertIsNone(unknown['achievements']['percentage'])
        bad=await self.client.patch(f'/tracking/games/entries/{self.unknown}',json={
            'revision':unknown['revision'],'achievement_mode':'targeted'})
        self.assertEqual(bad.status_code,409)

    async def test_achievement_bounds_stale_catalogue_and_cross_work_selection(self):
        row = await self.save()
        for payload, code in (({'achievement_mode': 'count', 'achievement_count': 4, 'expected_achievement_total': 3}, 422),
                              ({'achievement_mode': 'count', 'achievement_count': 1, 'expected_achievement_total': 2}, 409),
                              ({'achievement_mode': 'targeted', 'unlocked_ids': [999999], 'expected_achievement_total': 3}, 422)):
            r = await self.client.patch(f'/tracking/games/entries/{self.base}', json={'revision': row['revision'], **payload})
            self.assertEqual(r.status_code, code, r.text)
        unchanged = (await self.client.get(f'/tracking/games/works/{self.base}')).json()
        self.assertEqual(unchanged['revision'], row['revision'])
        self.assertIsNone(unchanged['achievements']['mode'])

    async def test_count_unknown_to_known_catalogue_requires_review_without_changing_saved_progress(self):
        row=await self.save(self.unknown,achievement_mode='count',achievement_count=1)
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.unknown)
            work.attributes={**work.attributes,'achievement_catalogue':{'status':'partial','total':4}}
            await db.commit()
        response=await self.client.patch(f'/tracking/games/entries/{self.unknown}',json={
            'revision':row['revision'],'achievement_mode':'count','achievement_count':2,'expected_achievement_total':None})
        self.assertEqual(response.status_code,409,response.text)
        saved=(await self.client.get(f'/tracking/games/works/{self.unknown}')).json()
        self.assertEqual(saved['revision'],row['revision']);self.assertEqual(saved['achievements']['count'],1)
        saved=await self.save(self.unknown,revision=row['revision'],achievement_mode='count',achievement_count=2,expected_achievement_total=4)
        self.assertEqual(saved['achievements']['percentage'],50);self.assertEqual(saved['achievements']['exact_count'],0)

    async def test_incremental_achievement_updates_preserve_unloaded_evidence(self):
        row = await self.save(achievement_mode='targeted', expected_achievement_total=3,
                              unlocked_ids=self.achievement_ids[:2])
        row = await self.save(revision=row['revision'], achievement_mode='targeted', expected_achievement_total=3,
                              unlock_updates={str(self.achievement_ids[2]): True})
        self.assertEqual(row['achievements']['exact_count'], 3)
        row = await self.save(revision=row['revision'], achievement_mode='targeted', expected_achievement_total=3,
                              unlock_updates={str(self.achievement_ids[0]): False})
        self.assertEqual(row['achievements']['exact_count'], 2)
        page = (await self.client.get(f'/tracking/games/works/{self.base}/achievements?limit=1&offset=1')).json()
        self.assertTrue(page['results'][0]['unlocked'])

    async def test_game_details_include_only_current_viewers_tracking_and_verified_base_link(self):
        from core.media_details import catalogue_title
        await self.save(notes='Owner only', status='playing')
        async with self.Session() as db:
            entity = await db.get(CatalogueEntity, self.base)
            entity.attributes={**entity.attributes,'platforms':[{'id':'6','name':'Windows'},{'id':'14','name':'Mac'},
                {'id':'3','name':'Linux'},{'id':'7','name':'PlayStation'}]}
            own = await catalogue_title(db, entity, self.user.id)
            self.assertEqual(own['platforms'],['PC','PlayStation'])
            other = await catalogue_title(db, entity, self.other.id)
            child = await catalogue_title(db, await db.get(CatalogueEntity, self.child), self.user.id)
        self.assertEqual(own['entry']['notes'], 'Owner only')
        self.assertIsNone(other['entry'])
        self.assertEqual(own['subject'], {'kind': 'game', 'catalogue_id': self.base})
        self.assertEqual(child['base_game']['id'], self.base)
        self.assertIsNone(child['entry'])

    async def test_game_and_expansion_share_cards_exclude_private_tracking(self):
        from core.share_preview import card_data
        await self.install_public_game_read_models()
        await self.save(notes='Never in a preview',score=9)
        async with self.Session() as db:
            for identifier in (self.base, self.child):
                card, _ = await card_data(db, f'/games/{identifier}')
                self.assertNotIn('Never in a preview', str(card))
                self.assertEqual(card['stats'], [])
            with self.assertRaises(HTTPException) as excluded:
                await card_data(db, f'/games/{self.pack}')
            self.assertEqual(excluded.exception.status_code, 404)

    async def test_anonymous_game_details_are_restricted_without_changing_public_navigation(self):
        await self.save(notes='Private game note',status='playing')
        self.viewer=None
        access=await self.client.get('/profile/public-access-status')
        self.assertTrue(access.json()['enable_logged_out_navigation'])
        response=await self.client.get(f'/catalogue/entities/{self.base}/details')
        self.assertEqual(response.status_code,403,response.text)
        self.assertNotIn('Private game note',response.text)
        self.assertEqual((await self.client.get('/tracking/people/player/header')).status_code,200)

    async def test_game_list_pages_filter_the_whole_collection_and_exclude_retained_expansions(self):
        await self.save(status='completed', score=9)
        child = await self.client.patch(f'/tracking/games/children/{self.child}', json={'status': 'paused', 'score': 8})
        self.assertEqual(child.status_code, 200, child.text)
        async with self.Session() as db:
            for index in range(65):
                game = CatalogueEntity(kind='game', name=f'Library {index:03}', attributes={
                    'game_class': 'game', 'release_date': '2020-01-01', 'genres': ['Adventure']})
                db.add(game)
                await db.flush()
                db.add(GameEntry(user_id=self.user.id, work_id=game.id, status='playing', total_seconds=index * 3600))
            late = CatalogueEntity(kind='game', name='Zulu % game', attributes={
                'game_class': 'game', 'release_date': '2024-01-01', 'genres': ['Role-playing (RPG)']})
            db.add(late)
            await db.flush()
            db.add(GameEntry(user_id=self.user.id, work_id=late.id, status='planning'))
            await db.commit()
            late_id = late.id
        first = (await self.client.get('/tracking/games/users/player/list?limit=50')).json()
        second = (await self.client.get('/tracking/games/users/player/list?limit=50&offset=50')).json()
        self.assertEqual(first['total'], 68)
        self.assertEqual(len(first['results']), 50)
        self.assertEqual(len(second['results']), 18)
        complete = (await self.client.get('/tracking/games/users/player/list?complete=true&offset=50&limit=1')).json()
        self.assertEqual((complete['total'], complete['offset'], len(complete['results'])), (68, 0, 68))
        self.assertEqual([r['subject']['catalogue_id'] for r in complete['results']],
            [r['subject']['catalogue_id'] for r in first['results'] + second['results']])
        self.assertFalse({r['subject']['catalogue_id'] for r in first['results']} & {r['subject']['catalogue_id'] for r in second['results']})
        grouped = (await self.client.get('/tracking/games/users/player/list?grouped=true&limit=50')).json()
        tail = (await self.client.get('/tracking/games/users/player/list?grouped=true&offset=50&limit=50')).json()
        self.assertEqual(grouped['group_counts'], {'playing': 65, 'completed': 1, 'paused': 1, 'planning': 1})
        self.assertEqual([r['status'] for r in grouped['results'] + tail['results']],
            ['playing'] * 65 + ['completed', 'paused', 'planning'])
        self.assertEqual({r['subject']['catalogue_id'] for r in grouped['results'] + tail['results']},
            {r['subject']['catalogue_id'] for r in complete['results']})
        filtered_groups = (await self.client.get('/tracking/games/users/player/list?grouped=true&year=2024')).json()
        self.assertEqual(filtered_groups['group_counts'], {'planning': 1})
        self.assertEqual(filtered_groups['status_counts']['playing'], 65)
        self.assertEqual(first['status_counts']['paused'], 1)
        self.assertEqual(first['status_counts']['playing'], 65)
        self.assertEqual(first['years'], ['2024', '2020'])
        self.assertEqual(first['genres'], ['Adventure', 'Role-playing (RPG)'])
        self.assertTrue(first['profile']['owner'])
        filtered = (await self.client.get('/tracking/games/users/player/list', params={
            'q': '%', 'genre': 'Role-playing (RPG)', 'year': '2024', 'status': 'planning', 'limit': 1})).json()
        self.assertEqual(filtered['total'], 1)
        self.assertEqual(filtered['results'][0]['subject']['catalogue_id'], late_id)
        self.assertEqual(filtered['results'][0]['year'], '2024')
        self.assertEqual((await self.client.get('/tracking/games/users/player/list?year=bad')).status_code, 422)
        async with self.Session() as db:
            base = await db.scalar(select(GameEntry).where(GameEntry.user_id == self.user.id, GameEntry.work_id == self.base))
            revision = base.revision
        await self.client.delete(f'/tracking/games/entries/{self.base}?confirmed=true&revision={revision}')
        after = (await self.client.get('/tracking/games/users/player/list')).json()
        self.assertEqual(after['total'], 66)
        self.assertNotIn('paused', after['status_counts'])

    async def test_bounded_game_window_matches_live_after_edit_and_visibility_change(self):
        from sqlalchemy import event

        saved = await self.save(status='completed', score=8, notes='Owner only')
        await self.client.patch(f'/tracking/games/children/{self.child}', json={'status': 'paused', 'score': 7})
        await self.client.put(f'/tracking/games/favorites/{self.base}', json={'favorite': True})
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                importlib.import_module('migrations.versions.mt135_game_list_facts').upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        path = '/tracking/games/users/player/list'
        for viewer in (self.user, self.other):
            self.viewer = viewer
            for params in ({'grouped': True, 'limit': 1}, {'offset': 1, 'limit': 1, 'sort': 'score'},
                           {'offset': 50}, {'favorites': True}, {'q': '%'}):
                with patch('core.profile_list_read_model.enabled', return_value=False):
                    reference = await self.client.get(path, params=params)
                statements = []
                def capture(conn, cursor, statement, parameters, context, many):
                    statements.append(statement)
                event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
                try:
                    with patch('core.profile_list_read_model.enabled', return_value=True):
                        actual = await self.client.get(path, params=params)
                finally:
                    event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
                self.assertEqual(actual.status_code, 200, actual.text)
                self.assertEqual(actual.json(), reference.json())
                self.assertEqual(len(statements), 1)
        self.viewer = self.user
        with patch('core.profile_list_read_model.enabled', return_value=True):
            seeded = (await self.client.get(path, params={'grouped': True, 'limit': 1,
                                                          'include_resident_list': True})).json()
            self.assertEqual(len(seeded['results']), 1)
            self.assertEqual(len(seeded['resident_rows']), 1)
            self.assertTrue(seeded['local_filter_index']['complete'])
            self.assertEqual({row[0] for row in seeded['local_filter_index']['results']}, {self.base, self.child})
            for budget in ('_RESIDENT_LIMIT', '_RESIDENT_BYTES'):
                with patch(f'core.game_profile_window.{budget}', 1):
                    bounded = (await self.client.get(path, params={'grouped': True, 'limit': 1,
                                                                   'include_resident_list': True})).json()
                self.assertEqual(bounded['results'], seeded['results'])
                self.assertNotIn('resident_rows', bounded)
                self.assertNotIn('local_filter_index', bounded)
            async with self.Session.begin() as db:
                entry = await db.scalar(select(GameEntry).where(GameEntry.work_id == self.base))
                entry.notes = 'Long note ' * 900
            with patch('core.game_profile_window._RESIDENT_BYTES', 8192):
                oversized = (await self.client.get(path, params={'grouped': True, 'limit': 1,
                                                                 'include_resident_list': True})).json()
            self.assertEqual(len(oversized['results']), 1)
            self.assertNotIn('resident_rows', oversized)
        fact = text('SELECT xmin::text FROM game_list_facts WHERE id=:id')
        async with self.Session.begin() as db:
            before = await db.scalar(fact, {'id': self.base})
            self.assertIsNotNone(before)
            game = await db.get(CatalogueEntity, self.base)
            game.attributes = {**game.attributes, 'summary': 'Unrelated edit'}
        await self.save(revision=saved['revision'], notes='Committed edit')
        with patch('core.profile_list_read_model.enabled', return_value=True):
            owner = await self.client.get(path, params={'favorites': True})
            self.assertEqual(owner.json()['results'][0]['notes'], 'Committed edit')
            async with self.Session.begin() as db:
                self.assertEqual(await db.scalar(fact, {'id': self.base}), before)
                game = await db.get(CatalogueEntity, self.base)
                game.name = 'Revised game'
                game.attributes = {**game.attributes, 'genres': ['Strategy'], 'release_date': '2025-01-02'}
            filtered = await self.client.get(path, params={'q': 'revised', 'genre': 'Strategy', 'year': 2025})
            self.assertEqual(filtered.json()['total'], 1)
            self.assertIn('Strategy', filtered.json()['genres'])
            async with self.Session.begin() as db:
                profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user.id))
                profile.privacy_level = PrivacyLevel.private
            self.viewer = self.other
            self.assertEqual((await self.client.get(path)).status_code, 403)
            self.assertEqual((await self.client.get(path.replace('player', 'missing'))).status_code, 404)

    async def test_game_list_index_is_complete_compact_and_matches_server_membership(self):
        await self.save(status='completed', score=9, notes='Never in compact index')
        await self.client.patch(f'/tracking/games/children/{self.child}', json={'status':'paused','score':8})
        await self.client.put(f'/tracking/games/favorites/{self.base}', json={'favorite':True})
        response=await self.client.get('/tracking/games/users/player/index')
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.headers['cache-control'],'private, no-store')
        data=response.json()
        self.assertTrue(data['complete'])
        self.assertNotIn('Never in compact index',response.text)
        self.assertNotIn('image_url',response.text)
        self.assertEqual({row[0] for row in data['results']},{self.base,self.child})
        self.assertTrue(all(len(row)==11 for row in data['results']))
        base=next(row for row in data['results'] if row[0]==self.base)
        child=next(row for row in data['results'] if row[0]==self.child)
        self.assertEqual(base[2:4],['completed',9])
        self.assertTrue(base[8])
        self.assertEqual(child[9],self.base)
        server=(await self.client.get('/tracking/games/users/player/list?complete=true&sort=title')).json()
        self.assertEqual([row[0] for row in sorted(data['results'],key=lambda row:row[10])],
            [row['subject']['catalogue_id'] for row in server['results']])
        capped=(await self.client.get('/tracking/games/users/player/index?limit=1')).json()
        self.assertEqual(capped,{'complete':False,'results':[],
            'category_presentation':data['category_presentation']})
        self.viewer=self.other
        public=(await self.client.get('/tracking/games/users/player/index')).json()
        self.assertEqual(public,data)
        self.viewer=self.user
        async with self.Session() as db:
            games=[CatalogueEntity(kind='game',name=name,attributes={'game_class':'game'})
                for name in ('! Odd','I game','İ game','Éclair','alpha','Zulu')]
            db.add_all(games)
            await db.flush()
            db.add_all([GameEntry(user_id=self.user.id,work_id=game.id,status='playing') for game in games])
            await db.commit()
        ranked=(await self.client.get('/tracking/games/users/player/index')).json()['results']
        ordered=(await self.client.get('/tracking/games/users/player/list?complete=true&sort=title')).json()['results']
        self.assertEqual([row[0] for row in sorted(ranked,key=lambda row:row[10])],
            [row['subject']['catalogue_id'] for row in ordered])

    async def test_game_list_row_batches_gate_membership_notes_and_profile_privacy(self):
        await self.save(notes='Owner only',status='playing')
        pin='https://cdn2.steamgriddb.com/hero/pinned.png'
        await self.client.put(f'/tracking/games/works/{self.base}/banner',json={'image':pin})
        path='/tracking/games/users/player/rows'
        params=[('ids',self.unknown),('ids',self.base),('ids',self.base),('ids',self.child)]
        response=await self.client.get(path,params=params)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual([row['subject']['catalogue_id'] for row in response.json()],[self.base])
        self.assertEqual(response.json()[0]['notes'],'Owner only')
        self.assertEqual(response.json()[0]['backdrop'],pin)
        self.assertEqual(response.json()[0]['backdrop_mobile'],pin)
        self.assertEqual(response.json()[0]['pinned_banner'],pin)
        await self.client.patch(f'/tracking/games/children/{self.child}',json={'status':'paused'})
        ordered=await self.client.get(path,params=[('ids',self.child),('ids',self.base),('ids',self.child)])
        self.assertEqual([row['subject']['catalogue_id'] for row in ordered.json()],[self.child,self.base])
        self.assertEqual((await self.client.get(path)).status_code,422)
        self.assertEqual((await self.client.get(path,params=[('ids',self.base)]*101)).status_code,422)
        self.assertEqual((await self.client.get(path,params={'ids':0})).status_code,422)
        self.viewer=self.other
        public=(await self.client.get(path,params=params)).json()
        self.assertIsNone(public[0]['notes'])
        self.assertIsNone(public[0]['revision'])
        self.assertIsNone(public[0]['pinned_banner'])
        self.assertNotEqual(public[0]['backdrop'],pin)
        async with self.Session() as db:
            profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==self.user.id))
            profile.privacy_level=PrivacyLevel.private
            await db.commit()
        for route in ('rows?ids='+str(self.base),'index'):
            self.assertEqual((await self.client.get('/tracking/games/users/player/'+route)).status_code,403)
        self.viewer=None
        self.assertEqual((await self.client.get(path,params=params)).status_code,401)

    async def test_currently_playing_shelf_is_bounded_and_owner_scoped(self):
        await self.save(status='playing', total_seconds=3600)
        child = await self.client.patch(f'/tracking/games/children/{self.child}', json={'status': 'playing'})
        self.assertEqual(child.status_code, 200)
        shelf = await self.client.get('/tracking/games/playing?limit=1')
        self.assertEqual(shelf.status_code, 200, shelf.text)
        self.assertEqual(shelf.json()['total'], 1)
        self.assertEqual(shelf.json()['results'][0]['subject']['catalogue_id'], self.base)
        self.viewer = self.other
        self.assertEqual((await self.client.get('/tracking/games/playing')).json(), {'results': [], 'total': 0})
        self.viewer = None
        self.assertEqual((await self.client.get('/tracking/games/playing')).status_code, 401)

    async def test_favorites_without_membership_have_private_safe_pages_and_independent_order(self):
        async with self.Session() as db:
            extras = [CatalogueEntity(kind='game', name=f'Favorite {index}', attributes={'game_class': 'game'}) for index in range(3)]
            db.add_all(extras)
            await db.commit()
            extra_ids = [game.id for game in extras]
            db.add(GameFavorite(user_id=self.other.id, work_id=extra_ids[-1], position=0))
            await db.commit()
        identifiers = [self.base, self.unknown, *extra_ids[:2]]
        for identifier in identifiers:
            response = await self.client.put(f'/tracking/games/favorites/{identifier}', json={'favorite': True})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()['listed'])
        self.assertEqual((await self.client.get('/tracking/games/users/player/list')).json()['total'], 0)
        response = await self.client.put('/tracking/games/favorites/order', json={'work_ids': identifiers[:2][::-1]})
        self.assertEqual(response.status_code, 200, response.text)
        page = (await self.client.get('/tracking/games/users/player/favorites?limit=2')).json()
        self.assertEqual(page['total'], 4)
        self.assertEqual([row['subject']['catalogue_id'] for row in page['results']], identifiers[:2][::-1])
        self.assertEqual([row['subject']['catalogue_id'] for row in (await self.client.get('/tracking/games/users/player/favorites?limit=2&offset=2')).json()['results']], identifiers[2:])
        self.assertTrue(all(row['status'] is None and row['achievements']['mode'] is None for row in page['results']))
        for payload, status in (([identifiers[0], identifiers[0]], 422), ([extra_ids[-1]], 409)):
            response = await self.client.put('/tracking/games/favorites/order', json={'work_ids': payload})
            self.assertEqual(response.status_code, status, response.text)
        self.viewer = self.other
        await self.client.patch('/tracking/preferences', json={'show_games': False})
        public = await self.client.get('/tracking/games/users/player/favorites')
        self.assertEqual(public.status_code, 200)
        self.assertFalse(public.json()['profile']['owner'])
        self.assertTrue(all(row['revision'] is None and row['notes'] is None for row in public.json()['results']))
        self.viewer = None
        self.assertEqual((await self.client.get('/tracking/people/player/header')).status_code, 200)
        self.assertEqual((await self.client.get('/tracking/people/player')).status_code, 200)
        self.assertEqual((await self.client.get('/tracking/games/users/player/favorites')).status_code, 401)
        async with self.Session() as db:
            profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user.id))
            profile.privacy_level = PrivacyLevel.private
            await db.commit()
        self.assertEqual((await self.client.get('/tracking/games/users/player/favorites')).status_code, 401)
        self.assertEqual((await self.client.get('/tracking/people/player/header')).status_code, 403)
        keyed = await self.client.get('/tracking/games/users/player/favorites', headers={'X-Api-Key': self.user.api_key})
        self.assertEqual(keyed.status_code, 200, keyed.text)
        self.assertTrue(keyed.json()['profile']['owner'])

    async def test_concurrent_favorites_and_legacy_position_backfill(self):
        responses = await asyncio.gather(*(self.client.put(f'/tracking/games/favorites/{identifier}', json={'favorite': True}) for identifier in (self.base, self.unknown)))
        self.assertTrue(all(response.status_code == 200 for response in responses))
        async with self.Session() as db:
            positions = list((await db.scalars(select(GameFavorite.position).where(GameFavorite.user_id == self.user.id))).all())
            self.assertEqual(sorted(positions), [0, 1])
        migration = importlib.import_module('migrations.versions.mt059_game_favorite_order')
        def legacy_round_trip(conn):
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
                migration.upgrade()
        async with self.engine.begin() as conn:
            await conn.run_sync(legacy_round_trip)
        async with self.Session() as db:
            rows = (await db.execute(select(GameFavorite.work_id, GameFavorite.position).where(GameFavorite.user_id == self.user.id).order_by(GameFavorite.position))).all()
            self.assertEqual(rows, [(self.base, 0), (self.unknown, 1)])
        swapped = await self.client.put('/tracking/games/favorites/order', json={'work_ids': [self.unknown, self.base]})
        self.assertEqual(swapped.status_code, 200, swapped.text)

    async def test_public_game_activity_omits_notes_and_preserves_fixed_windows_and_achievement_unknowns(self):
        row = await self.save(status='playing', total_seconds=3600, notes='Never public notes',
            achievement_mode='targeted', expected_achievement_total=3, unlocked_ids=self.achievement_ids[:1])
        first = (await self.client.get('/tracking/games/users/player/activity')).json()['results']
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0]['key'].startswith('game:'))
        self.assertNotIn('Never public notes', str(first))
        self.assertNotIn('changed', first[0]['payload'])
        self.assertNotIn('achievement_percentage', first[0]['payload'])
        row = await self.save(revision=row['revision'], notes='Another private note')
        unchanged = (await self.client.get('/tracking/games/users/player/activity')).json()['results']
        self.assertEqual(unchanged, first)
        async with self.Session() as db:
            activity = await db.scalar(select(GameActivity).where(GameActivity.user_id == self.user.id))
            activity.payload = {**activity.payload, 'window_started_at': (datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(hours=25)).isoformat()}
            # A recent edit cannot extend a window whose first event is old.
            activity.created_at = datetime.now(timezone.utc).replace(tzinfo=None)
            await db.commit()
        row = await self.save(revision=row['revision'], total_seconds=7200)
        current = (await self.client.get('/tracking/games/users/player/activity')).json()['results']
        self.assertEqual(current, [])
        async with self.Session() as db:
            db.add_all([GameActivity(user_id=self.user.id, work_id=self.base, status='playing', payload={'changed': ['notes']}) for _ in range(70)])
            await db.commit()
        self.assertEqual(len((await self.client.get('/tracking/games/users/player/activity')).json()['results']), 0)

    async def test_game_status_transitions_are_separate_activity_cards(self):
        row = await self.save(status='playing')
        for status in ('played', 'completed', 'dropped'):
            row = await self.save(revision=row['revision'], status=status)

        results = (await self.client.get('/tracking/games/users/player/activity')).json()['results']
        self.assertEqual([card['status'] for card in results[:4]], ['dropped', 'completed', 'played', 'playing'])
        self.assertTrue(all(card['payload']['status_changed'] for card in results[:4]))
        self.assertEqual(len({card['key'] for card in results[:4]}), 4)

    async def test_played_activity_is_replaced_by_a_later_status(self):
        row = await self.save(status='played', total_seconds=5400)
        row = await self.save(revision=row['revision'], score=8)
        played = (await self.client.get('/tracking/games/users/player/activity')).json()['results']
        self.assertEqual(len(played), 1)
        self.assertEqual(played[0]['status'], 'played')
        self.assertTrue(played[0]['payload']['rating_changed'])
        row = await self.save(revision=row['revision'], status='completed')

        results = (await self.client.get('/tracking/games/users/player/activity')).json()['results']
        self.assertEqual([card['status'] for card in results], ['completed'])

    async def test_game_following_and_social_enforce_privacy_and_exclude_unlisted_children(self):
        row = await self.save(status='completed', score=9, total_seconds=0)
        child = await self.client.patch(f'/tracking/games/children/{self.child}', json={'status': 'completed', 'score': 8})
        self.assertEqual(child.status_code, 200, child.text)
        async with self.Session() as db:
            db.add(Follow(follower_id=self.other.id, following_id=self.user.id))
            await db.commit()
        self.viewer = self.other
        feed = (await self.client.get('/tracking/games/activity')).json()['results']
        self.assertEqual({row['media']['id'] for row in feed}, {self.base, self.child})
        social = (await self.client.get(f'/tracking/games/works/{self.base}/social')).json()
        self.assertEqual([person['username'] for person in social['people']], ['player'])
        self.assertEqual(social['people'][0]['total_seconds'], 0)
        self.viewer = self.user
        row = await self.save(revision=row['revision'], total_seconds=7200)
        self.viewer = self.other
        social = (await self.client.get(f'/tracking/games/works/{self.base}/social')).json()
        self.assertEqual(social['people'][0]['total_seconds'], 7200)
        self.assertEqual(social['activities'], [])
        self.assertEqual([row['user_id'] for row in social['following_activities']], [self.user.id])
        async with self.Session() as db:
            profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user.id))
            profile.privacy_level = PrivacyLevel.private
            await db.commit()
        self.assertEqual((await self.client.get('/tracking/games/activity')).json()['results'], [])
        private_social = (await self.client.get(f'/tracking/games/works/{self.base}/social')).json()
        self.assertEqual(private_social['people'], [])
        self.assertEqual(private_social['following_activities'], [])
        self.assertEqual((await self.client.get('/tracking/games/users/player/activity')).status_code, 403)
        self.viewer = self.user
        own = (await self.client.get(f'/tracking/games/works/{self.base}/social')).json()
        self.assertEqual(own['people'][0]['self'], True)
        self.assertEqual([row['user_id'] for row in own['activities']], [self.user.id])
        self.assertEqual(own['following_activities'], [])
        removed = await self.client.delete(f'/tracking/games/children/{self.child}?revision={child.json()["revision"]}')
        self.assertEqual(removed.status_code, 200)
        visible = (await self.client.get('/tracking/games/users/player/activity')).json()['results']
        self.assertEqual([row['media']['id'] for row in visible], [self.base])

    async def test_game_detail_following_ratings_share_social_status_and_score_order(self):
        from core.media_details import catalogue_title

        self.viewer = self.other
        async with self.Session() as db:
            db.add(GameEntry(user_id=self.other.id, work_id=self.base, status='completed', score=10))
            for name, status, score, privacy in (
                ('completed', 'completed', 7, PrivacyLevel.public),
                ('played', 'played', 9, PrivacyLevel.public),
                ('playing', 'playing', 10, PrivacyLevel.public),
                ('unrated', 'played', None, PrivacyLevel.public),
                ('private', 'completed', 10, PrivacyLevel.private),
            ):
                person = User(username=name, email=f'{name}@example.test', api_key=f'{name}-key', games_access=True)
                db.add(person)
                await db.flush()
                db.add_all([UserProfileData(user_id=person.id, privacy_level=privacy),
                            Follow(follower_id=self.other.id, following_id=person.id),
                            GameEntry(user_id=person.id, work_id=self.base, status=status, score=score)])
            await db.commit()
            game = await db.get(CatalogueEntity, self.base)
            details = await catalogue_title(db, game, self.other.id)
            anonymous = await catalogue_title(db, game)

        self.assertEqual([(person['status'], person['score']) for person in details['friends']],
                         [('played', 9), ('completed', 7), ('playing', 10)])
        self.assertAlmostEqual(details['friends_average'], 26 / 3)
        self.assertEqual((anonymous['friends'], anonymous['friends_average']), ([], None))
        social = (await self.client.get(f'/tracking/games/works/{self.base}/social')).json()
        self.assertEqual([person['username'] for person in social['people']],
                         ['other', 'played', 'completed', 'unrated', 'playing'])

    async def test_late_first_completion_fact_reprojects_old_activity_without_replacing_it(self):
        row=await self.save(status='completed',finish_date='2000-01-01',total_seconds=36000)
        async with self.Session() as db:
            activity=await db.scalar(select(GameActivity).where(GameActivity.work_id==self.base))
            activity.created_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(days=2)
            await db.commit()
        path='/tracking/games/users/player/activity'
        original=(await self.client.get(path)).json()['results']
        self.assertIsNone(original[0]['payload']['completion_seconds'])
        for seconds in (7200,3600,0,None):
            row=await self.save(revision=row['revision'],completion_seconds=seconds)
            current=(await self.client.get(path)).json()['results']
            self.assertEqual(len(current),1)
            self.assertEqual(current[0]['key'],original[0]['key'])
            self.assertEqual(current[0]['created_at'],original[0]['created_at'])
            self.assertEqual(current[0]['payload']['completion_seconds'],seconds)
            self.assertEqual(row['total_seconds'],36000)
            social=(await self.client.get(f'/tracking/games/works/{self.base}/social')).json()
            self.assertEqual(social['activities'][0]['payload']['completion_seconds'],seconds)

    async def test_details_retain_complete_gallery_and_protected_primary_choice(self):
        rows=[f'https://images.igdb.com/igdb/image/upload/t_thumb/sc{i}.jpg' for i in range(23)]
        selected=rows[-1]
        async with self.Session() as db:
            work=await db.get(CatalogueEntity,self.base)
            work.attributes={**work.attributes,'artwork':[selected,*rows[:-1]],'scene_artwork':rows,'artwork_policy_version':1}
            work.protected_fields=['attributes.artwork']
            await db.commit()
        response=await self.client.get(f'/catalogue/entities/{self.base}/details')
        self.assertEqual(response.status_code,200,response.text)
        data=response.json()
        self.assertEqual(data['backdrop'],selected)
        self.assertEqual(len(data['artwork']),21)
        self.assertEqual(set(data['artwork']),set(rows)-{selected,rows[0]})
        self.assertEqual(data['artwork_preview']['image'],rows[0])

    async def test_visibility_does_not_block_direct_links_or_public_profiles_and_notes_stay_private(self):
        await self.save(notes='Private note', status='playing')
        prefs = await self.client.patch('/tracking/preferences', json={'show_games': False, 'show_movies_series': False})
        self.assertEqual(prefs.status_code, 200, prefs.text)
        self.assertFalse(prefs.json()['show_games'])
        self.assertTrue(prefs.json()['combine_lists'])
        self.assertEqual((await self.client.get(f'/tracking/games/works/{self.base}')).json()['notes'], 'Private note')
        self.viewer = self.other
        public = await self.client.get('/tracking/games/users/player/list')
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.json()['total'], 1)
        self.assertIsNone(public.json()['results'][0]['notes'])
        self.assertIsNone(public.json()['results'][0]['revision'])
        async with self.Session() as db:
            profile = await db.get(UserProfileData, self.user.id)
            # The profile key is not user_id in all schema generations.
            if profile is None:
                profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user.id))
            profile.privacy_level = PrivacyLevel.private
            await db.commit()
        self.assertEqual((await self.client.get('/tracking/games/users/player/list')).status_code, 403)
        self.viewer = None
        self.assertEqual((await self.client.get('/tracking/games/users/player/list')).status_code, 401)

    async def test_database_rejects_cross_owner_or_wrong_work_children_and_independent_packs(self):
        await self.save()
        async with self.Session() as db:
            for values in ({'user_id': self.other.id, 'work_id': self.child, 'base_work_id': self.base, 'base_entry_id': 1},
                           {'user_id': self.user.id, 'work_id': self.child, 'base_work_id': self.unknown, 'base_entry_id': 1}):
                actual_id = await db.scalar(select(GameEntry.id).where(GameEntry.work_id == self.base))
                values['base_entry_id'] = actual_id
                db.add(GameChildState(**values))
                with self.assertRaises(IntegrityError):
                    await db.commit()
                await db.rollback()
            db.add(GameEntry(user_id=self.user.id, work_id=self.pack))
            with self.assertRaises(IntegrityError):
                await db.commit()
            await db.rollback()

    async def test_concurrent_base_removal_and_child_save_cannot_leave_orphan_membership(self):
        base = await self.save()

        async def save_child():
            async with self.Session() as db:
                try:
                    return await game_tracking.save_child(db, self.user.id, self.child, ChildPatch(status='completed'), listed=True)
                except HTTPException as error:
                    self.assertEqual(error.status_code, 409)

        async def remove_base():
            async with self.Session() as db:
                await game_tracking.remove_entry(db, self.user.id, self.base, base['revision'])

        await asyncio.gather(save_child(), remove_base())
        async with self.Session() as db:
            self.assertIsNone(await db.scalar(select(GameEntry).where(GameEntry.work_id == self.base)))
            child = await db.scalar(select(GameChildState).where(GameChildState.work_id == self.child))
            if child:
                self.assertIsNone(child.base_entry_id)

    async def test_migration_round_trip(self):
        migration = importlib.import_module('migrations.versions.mt058_games_tracking')
        favorites = importlib.import_module('migrations.versions.mt059_game_favorite_order')
        statistics = importlib.import_module('migrations.versions.mt066_game_statistics')
        achievements = importlib.import_module('migrations.versions.mt069_game_achievement_catalogue')
        def round_trip(conn):
            with Operations.context(MigrationContext.configure(conn)):
                achievements.downgrade()
                statistics.downgrade()
                favorites.downgrade()
                migration.downgrade()
                migration.upgrade()
                favorites.upgrade()
                statistics.upgrade()
                achievements.upgrade()
        async with self.engine.begin() as conn:
            await conn.run_sync(round_trip)
        self.assertEqual((await self.client.get('/tracking/preferences')).status_code, 200)
