"""Game details reuse explicitly linked edition sources without rebinding games."""
import unittest
import importlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select

import test_games_pg as fixture
from core import catalogue
from core.catalogue_providers import CatalogueProviders
from core.game_edition_sources import WORKS_BUNDLE_ATTRIBUTE, edition_sources, steam_bundle_sources, steam_store
from core.game_metadata import request as request_metadata
from core.game_imdb_enrichment import now
from core.game_time_to_beat import GameTimeToBeat, JOB as ESTIMATE_JOB, snapshot
from core.steam_targets import work_map
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueRelationship, MetadataSnapshot, SteamPriceSnapshot
from models.games import GameAchievement, GameAchievementUnlock, GameEntry


APP = '3240220'
STORE_URL = f'https://store.steampowered.com/app/{APP}/'


def enhanced():
    return {
        'id': 334254, 'name': 'Fixture Enhanced', 'game_type': {'id': 10},
        'parent_game': {'id': 1020, 'name': 'Fixture Original', 'game_type': {'id': 0}},
        'websites': [{'url': STORE_URL}],
        'bundles': [{'id': 334647, 'name': 'Fixture Enhanced', 'game_type': {'id': 3},
                     'external_games': [{'uid': APP, 'url': STORE_URL, 'external_game_source': {'name': 'Steam'}}]}],
    }


class EditionEvidenceTests(unittest.TestCase):
    def test_unconfirmed_or_ambiguous_store_references_do_not_select_a_bundle(self):
        raw = enhanced()
        raw['websites'] = [{'url': 'https://store.steampowered.com/app/271590/'}]
        self.assertIsNone(edition_sources(raw)[1])
        raw = enhanced()
        raw['bundles'].append({**raw['bundles'][0], 'id': 334648})
        self.assertIsNone(edition_sources(raw)[1])

    def test_bundle_member_inherits_one_unambiguous_steam_app(self):
        raw = {
            'id': 81348, 'name': 'LiEat: The Lie-Eating Dragon & the Azure Dreameater',
            'game_type': {'id': 0},
            'bundles': [{
                'id': 35132, 'name': 'LiEat', 'game_type': {'id': 3},
                'external_games': [{'uid': '373770', 'url': 'https://store.steampowered.com/app/373770',
                    'external_game_source': {'name': 'Steam'}}],
            }],
        }
        sources, target = steam_bundle_sources(raw)
        self.assertEqual(sources['steam_bundle_id'], '35132')
        self.assertEqual(sources['steam_app_id'], '373770')
        self.assertEqual(target['identities'], [{'namespace': 'igdb.game', 'external_id': '35132'},
                                                {'namespace': 'steam.app', 'external_id': '373770'}])

    def test_ambiguous_bundle_apps_are_not_inherited(self):
        raw = {
            'id': 1, 'name': 'Ambiguous', 'game_type': {'id': 0},
            'bundles': [
                {'id': 2, 'name': 'One', 'game_type': {'id': 3},
                 'external_games': [{'uid': '10', 'external_game_source': {'name': 'Steam'}}]},
                {'id': 3, 'name': 'Two', 'game_type': {'id': 3},
                 'external_games': [{'uid': '11', 'external_game_source': {'name': 'Steam'}}]},
            ],
        }
        self.assertEqual(steam_bundle_sources(raw), (None, None))

    def test_bundle_source_policy_refreshes_existing_regular_games_once(self):
        from core.game_metadata import policy_refresh_needed
        from core.catalogue_normalize import GAME_ARTWORK_VERSION
        from core.game_release_dates import VERSION as RELEASE_VERSION
        self.assertTrue(policy_refresh_needed(SimpleNamespace(attributes={'game_class': 'game'}), {}))
        self.assertFalse(policy_refresh_needed(SimpleNamespace(attributes={'game_class': 'game'}),
                                              {'bundle_source_version': 1, 'release_precision_version': RELEASE_VERSION,
                                               'artwork_policy_version': GAME_ARTWORK_VERSION}))


class WorksBundleEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_primary_ingestion_projects_bundle_steam_evidence_for_regular_member(self):
        raw = {
            'id': 81348, 'name': 'LiEat: The Lie-Eating Dragon & the Azure Dreameater',
            'game_type': {'type': 'Main Game'},
            'bundles': [{
                'id': 35132, 'name': 'LiEat', 'game_type': {'type': 'Bundle'},
                'external_games': [{'uid': '373770',
                    'url': 'https://store.steampowered.com/app/373770',
                    'external_game_source': {'name': 'Steam'}}],
            }],
        }
        providers = CatalogueProviders()
        providers.igdb = AsyncMock(return_value=[raw])
        doc, _ = await providers._detail('igdb', 'game', 81348, primary_only=True)
        self.assertEqual(doc['work']['attributes']['igdb_edition_sources']['steam_app_id'], '373770')
        self.assertEqual(doc['work']['attributes']['igdb_edition_sources']['steam_bundle_id'], '35132')
        # A regular member inherits source evidence without claiming the bundle's identity.
        self.assertNotIn('edition_steam_bundle', doc)
        self.assertFalse(any(i['namespace'] == 'steam.app' for i in doc['work']['identities']))
        providers.igdb.assert_awaited_once()
        self.assertEqual(doc['coverage']['bundle_source_version'], 1)

    async def test_full_detail_verifies_one_game_family_after_primary_is_ready(self):
        edition = enhanced()
        premium = {'id': 98077, 'name': 'Fixture Premium Edition', 'game_type': {'id': 3}, 'version_parent': 1020}
        unrelated = {'id': 990, 'name': 'Another Game', 'game_type': {'id': 0}}
        ambiguous = {**edition, 'id': 334600}
        structured = {**ambiguous, 'websites': [], 'external_games': [
            {'uid': APP, 'external_game_source': {'name': 'Steam'}},
        ]}
        incomplete = {**ambiguous, 'websites': [{'missing_url': True}]}

        for other, expected in ((premium, '334647'), (unrelated, None), (ambiguous, None),
                (structured, None), (incomplete, None)):
            providers = CatalogueProviders()
            primary = AsyncMock()

            async def fetch(endpoint, query):
                if endpoint == 'characters':
                    return []
                if 'where bundles=' in query:
                    primary.assert_awaited_once()
                    self.assertIn('where bundles=(334647)', query)
                    return [edition, other]
                return [edition]

            providers.igdb = AsyncMock(side_effect=fetch)
            doc, _ = await providers._detail('igdb', 'game', 334254, on_primary=primary)
            proof = doc['work']['attributes'][WORKS_BUNDLE_ATTRIBUTE]
            self.assertEqual(proof.get('bundle_id'), expected)
            self.assertNotIn(WORKS_BUNDLE_ATTRIBUTE, primary.call_args.args[0]['work']['attributes'])
            self.assertEqual(providers.igdb.await_count, 3)

    async def test_primary_only_skips_bundle_membership_request(self):
        providers = CatalogueProviders()
        providers.igdb = AsyncMock(return_value=[enhanced()])
        doc, _ = await providers._detail('igdb', 'game', 334254, primary_only=True)
        providers.igdb.assert_awaited_once()
        self.assertNotIn(WORKS_BUNDLE_ATTRIBUTE, doc['work']['attributes'])

    async def test_halo_bundle_has_no_redundancy_probe(self):
        providers = CatalogueProviders()
        halo = {'id':7348,'name':'Halo: The Master Chief Collection','game_type':{'id':3}}
        providers.igdb = AsyncMock(side_effect=[[halo], []])
        doc, _ = await providers._detail('igdb','game',7348)
        self.assertEqual(providers.igdb.await_count,2)
        self.assertNotIn(WORKS_BUNDLE_ATTRIBUTE, doc['work']['attributes'])


@unittest.skipUnless(fixture.URL, 'Requires explicit disposable Games PostgreSQL')
class EditionSourceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.GamesDatabaseTests.asyncSetUp
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def install_read_model(self):
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for version in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation', 'mt111_game_detail_sources', 'mt112_game_detail_dlc', 'mt113_game_dlc_cards',
                                'mt150_read_model_field_scopes'):
                    importlib.import_module('migrations.versions.' + version).upgrade()
        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)

    async def test_prepared_overview_reuses_complete_credits_until_access_or_binding_changes(self):
        from sqlalchemy.orm.attributes import set_committed_value

        from core import game_read_model, related_read_model, game_imdb_enrichment
        from core.config import settings
        from core.game_artwork import ANIMATED_HERO, VERSION
        from core.game_info import GameInfo, view as info_view
        from core.game_imdb_enrichment import GameIMDbEnrichment, JOB, request, snapshot
        from core.game_metadata import GameMetadata
        from core.game_ratings import GameRatings, view as ratings_view
        from core.game_time_to_beat import view as estimate_view
        from core.read_models import Source, observe_sources, publish
        from models import GlobalSettings, UserProfileData
        from models.game_mapping import GameMappingGeneration
        from test_game_imdb_enrichment_pg import page
        from core.catalogue_normalize import GAME_ARTWORK_VERSION, normalize_igdb
        from core.game_release_dates import VERSION as RELEASE_VERSION
        from core.game_edition_sources import BUNDLE_SOURCE_VERSION

        class Provider:
            def validate(self, *args):
                pass

            async def detail(self, provider, kind, native, **kwargs):
                raw = dict(id=int(native), name="Hydrated game", slug="hydrated-game",
                           summary="Full primary synopsis", game_type={"id": 0, "type": "Main Game"},
                           cover={"url": "https://images.igdb.com/igdb/image/upload/t_thumb/source.jpg"},
                           genres=[{"id": 5, "name": "Adventure"}],
                           platforms=[{"id": 6, "name": "PC (Microsoft Windows)"}],
                           _characters=[{"id": 7001, "name": "Unvoiced Knight"}],
                           _coverage=dict(primary_complete=True, source_game_id=native, characters_complete=True,
                                          release_precision_version=RELEASE_VERSION, release_dates="provider_projection",
                                          bundle_source_version=BUNDLE_SOURCE_VERSION,
                                          artwork_policy_version=GAME_ARTWORK_VERSION, children_complete=True))
                return normalize_igdb(raw), {"game": raw}

        def info():return {'age_ratings':[{'board':'USK','region':'Germany','rating':'16','descriptors':[],'source':'steam'}],
            'requirements':{'minimum':[{'label':'Memory','value':'12 GB RAM'}],'recommended':[],'platform':'PC','source':'steam'}}

        def source_price(current=True):
            return {'itad_id':'018d937f-1212-7232-b23f-a046f6fd4a57','current':{'currency':'EUR','amountInt':549} if current else None,
                'historical_low':{'currency':'EUR','amountInt':199},'historical_low_at':'2024-06-27',
                'url':'https://store.steampowered.com/app/1245620/','payload':{'provider':'SOURCE_SENTINEL '*1000}}

        def component(part):
            if part=='critic':return {'score':94,'url':'https://www.metacritic.com/game/pc/fixture/','platform':'PC','source':'steam_store'}
            return {'positive':90 if part=='all_time' else 70,'negative':10 if part=='all_time' else 30,'total':100,
                'percentage':90 if part=='all_time' else 70,'description':'Positive','language':'english','purchase_type':'steam',
                'offtopic_filtered':True,'window_start':None if part=='all_time' else 1790120000,'window_end':None if part=='all_time' else 1792712000}

        await self.install_read_model()
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, self.base)
            work.attributes = {**work.attributes, 'igdb_id': '10'}
            db.add_all([CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id='10', source='igdb'),
                        CatalogueIdentity(entity_id=self.base, namespace='imdb.title', external_id='tt123', source='reviewed',
                                          evidence={'igdb_id': '10', 'evidence_revision': 'v1', 'title_type': 'videoGame'})])
            await request(db, self.base)

        provider = Provider()
        async with self.Session() as db:
            result = await catalogue.refresh_metadata(db, provider, 'igdb', 'game', '10', expected_entity_id=self.base)
            self.assertEqual(result['status'], 'updated')
        source = SimpleNamespace(credits=AsyncMock(return_value=page([], 0)))
        bindings = SimpleNamespace(source=source, resolve=AsyncMock(return_value={
            'status': 'bound', 'binding': {'id': 'tt123', 'evidence': {'evidence_revision': 'v1'}}}))
        self.assertEqual(await GameIMDbEnrichment(self.Session, bindings=bindings).run(self.base), 'ready')
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, self.base)
            work.attributes = {**work.attributes, 'achievement_catalogue': {
                'steam_app_id': '1245620', 'status': 'complete', 'total': 3, 'definitions_complete': True,
                'schema_enabled': True, 'schema_fetched_at': now().isoformat(), 'global_fetched_at': now().isoformat(),
            }}
            profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user.id))
            profile.country = 'DE'
            set_committed_value(self.user, 'profile', profile)
            await ratings_view(db, work, enqueue=True)
            await info_view(db, work, enqueue=True)
            await estimate_view(db, work, enqueue=True)
        ratings = SimpleNamespace(fetch=AsyncMock(side_effect=lambda app, part, stamp: component(part)))
        requirements = SimpleNamespace(fetch=AsyncMock(return_value=info()))
        estimates = SimpleNamespace(igdb=AsyncMock(return_value=[{'id': 1, 'game_id': 10, 'hastily': 3600}]))
        self.assertEqual(await GameRatings(self.Session, ratings).run(self.base), 'ready')
        self.assertEqual(await GameInfo(self.Session, requirements).run(self.base), 'ready')
        self.assertEqual(await GameTimeToBeat(self.Session, source=estimates).run(self.base), 'ready')
        async with self.Session() as db:
            prices = SimpleNamespace(steam_prices=AsyncMock(return_value=source_price()))
            self.assertEqual((await catalogue.refresh_prices(db, prices, self.base, '1245620', 'DE'))['status'], 'updated')
        self.assertTrue(await game_read_model.build(self.engine, self.base))
        banner = 'https://cdn2.steamgriddb.com/hero/animated.webp'
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, self.base)
            work.game_refresh_observations = {**(work.game_refresh_observations or {}), ANIMATED_HERO: {
                'binding': f'{VERSION}:1245620', 'fetched_at': now().isoformat(), 'image': banner,
            }}
            dependencies = await observe_sources(db, {Source('entity', self.base)})
            self.assertTrue(await publish(db, related_read_model.document_key(True, self.base), dependencies,
                {'relations': [], 'similar': [{'id': 42, 'type': 'series', 'url': '/title/42', '_anime': True}]}))
        statements = []
        documents = []
        all_sql = []

        def capture(conn, cursor, statement, params, context, many):
            all_sql.append(statement)
            # The overview includes job headers in the same statement. Count
            # only additional job reads when checking a stale observation.
            if JOB in params and 'read_model_documents' not in statement:
                statements.append(statement)
            if 'read_model_documents' in statement:
                documents.append(statement)

        async def overview():
            statements.clear()
            documents.clear()
            all_sql.clear()
            event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
            try:
                response = await self.client.get(f'/catalogue/entities/{self.base}/details')
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        with (patch.object(GameMetadata, 'ensure', AsyncMock(return_value=({'primary_ready': True}, False))) as ensure,
              patch('core.game_background.observe_work', AsyncMock()) as mapper,
              patch.object(game_read_model, 'enabled', return_value=True), patch.object(related_read_model, 'enabled', return_value=True),
              patch.object(settings, 'itad_api_key', 'fixture-itad-key')):
            first = await overview()
            settled = first['game_credit_status']
            self.assertEqual((settled['complete'], settled['received'], settled['total']), (True, 0, 0))
            self.assertFalse(statements)
            ensure.assert_not_awaited()
            mapper.assert_not_awaited()
            self.assertEqual(all_sql, documents)
            self.assertEqual(len(all_sql), 1)
            self.assertEqual(first['game_banner']['animation'], banner)
            self.assertEqual(first['prices'][0]['current']['amountInt'], 549)
            self.assertEqual(first['completion_estimates']['main_story_seconds'], 3600)
            self.assertEqual(first['game_ratings']['critic']['score'], 94)
            self.assertTrue(first['game_info_status']['complete'])
            self.assertEqual(first['similar'], [])
            async with self.Session.begin() as db:
                settings_row = await db.get(GlobalSettings, 1)
                settings_row.show_anime = True
            show = await overview()
            self.assertEqual(show['similar'], [{'id': 42, 'type': 'series', 'url': '/title/42'}])
            self.assertEqual(len(all_sql), 1)
            with (patch.object(settings, 'imdb_title_credit_access_revision', settings.imdb_title_credit_access_revision + 1),
                  patch.object(game_imdb_enrichment, 'defer_or_status', wraps=game_imdb_enrichment.defer_or_status) as check):
                self.assertEqual((await overview())['game_credit_status'], settled)
                check.assert_called_once()
                self.assertFalse(statements)
            async with self.Session.begin() as db:
                binding = await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace == 'imdb.title'))
                binding.evidence = {**binding.evidence, 'mapping_state': 'stale', 'evidence_revision': 'v2'}
                job = await db.scalar(snapshot(JOB, self.base))
                job.next_attempt_at = now()
                job.expires_at = None
            self.assertTrue((await overview())['game_credit_status']['pending'])
            self.assertEqual(len(statements), 1)

            async with self.Session.begin() as db:
                binding = await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace == 'imdb.title'))
                await db.delete(binding)
                work = await db.get(CatalogueEntity, self.base)
                db.add(GameMappingGeneration(id='fixture-imdb-generation', source='imdb', active=True, observed_at=now()))
                local_miss = {'dataset_generation': 'fixture-imdb-generation',
                              'local_revision': work.updated_at.isoformat(), 'names': ['hydrated game']}
            bindings.resolve.return_value = {'status': 'unmapped', 'checked_no_connection': True, 'local_miss': local_miss}
            self.assertEqual(await GameIMDbEnrichment(self.Session, bindings=bindings).run(self.base), 'unmapped')
            mapper.reset_mock()
            empty = (await overview())['game_credit_status']
            self.assertEqual((empty['state'], empty['complete'], empty['coverage']), ('ready', False, 'unmapped'))
            self.assertEqual(len(all_sql), 1)
            mapper.assert_not_awaited()

            from core.game_ratings import JOB as RATINGS_JOB, snapshot as ratings_snapshot
            async with self.Session.begin() as db:
                rating_job = await db.scalar(ratings_snapshot(RATINGS_JOB, self.base))
                recent = await db.scalar(ratings_snapshot('game_rating_recent', self.base))
                recent.expires_at = rating_job.next_attempt_at = rating_job.expires_at = now() - timedelta(seconds=1)
            self.assertEqual(await GameRatings(self.Session, ratings).run(self.base), 'ready')
            self.assertEqual((await overview())['game_credit_status'], empty)
            self.assertEqual(len(all_sql), 1)
            mapper.assert_not_awaited()

            async with self.Session.begin() as db:
                generation = await db.get(GameMappingGeneration, 'fixture-imdb-generation')
                generation.active = False
            with patch.object(game_imdb_enrichment, 'defer_or_status', wraps=game_imdb_enrichment.defer_or_status) as check:
                self.assertEqual((await overview())['game_credit_status'], empty)
                check.assert_called_once()
            self.assertEqual(len(all_sql), 1)
            mapper.assert_not_awaited()
        source.credits.assert_awaited_once()

    async def test_prepared_detail_preserves_viewer_state_and_invalidates_changed_artwork(self):
        from sqlalchemy.orm.attributes import set_committed_value

        from core import game_read_model
        from core.config import settings
        from core.game_metadata import GameMetadata
        from core.read_models import read_document
        from models import User, UserProfileData, UserSettings
        from models.base import PrivacyLevel
        from models.follows import Follow
        from models.games import GameFavorite

        await self.install_read_model()
        work_id = self.base
        path = f'/catalogue/entities/{work_id}/details?country=US'
        from core.game_artwork import set_banner
        pin = 'https://images.igdb.com/igdb/image/upload/t_1080p/selected.jpg'
        artwork_id = 'igdb.image:selected'
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, work_id)
            # The fixture initially has an unowned summary. Seed the Steam-owned
            # observation so merge_fields can refresh it with current timestamps.
            work.field_sources = {**(work.field_sources or {}), 'attributes.achievement_catalogue': 'steam'}
            catalogue.merge_fields(work, {'attributes': {'achievement_catalogue': {
                'steam_app_id': '1245620', 'status': 'complete', 'total': 3, 'definitions_complete': True,
                'schema_enabled': True, 'schema_fetched_at': now().isoformat(), 'global_fetched_at': now().isoformat(),
            }}}, 'steam')
            db.add(GameEntry(user_id=self.user.id, work_id=work_id, status='played', notes='owner only'))
            db.add(GameFavorite(user_id=self.user.id, work_id=work_id, position=0))
            await db.flush()
            db.add(GameAchievementUnlock(user_id=self.user.id, work_id=work_id, achievement_id=self.achievement_ids[0], source='manual'))
            profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == self.user.id))
            profile.country = 'DE'
            profile.game_banners = set_banner(profile.game_banners, work_id, pin, artwork_id)
            set_committed_value(self.user, 'profile', profile)
            friend = User(username='fixture-friend', email='fixture-friend@example.test', api_key='fixture-friend')
            db.add(friend)
            await db.flush()
            friend_id = friend.id
            db.add_all([Follow(follower_id=self.user.id, following_id=friend_id),
                        UserProfileData(user_id=friend_id, privacy_level=PrivacyLevel.public),
                        UserSettings(user_id=friend_id, preferences={'list_categories': {'game': {'labels': {'playing': 'On rotation'}}}}),
                        GameEntry(user_id=friend_id, work_id=work_id, status='playing', score=8, notes='friend private')])
            for country, currency, amount in (('DE', 'EUR', 100), ('US', 'USD', 200)):
                db.add(SteamPriceSnapshot(work_id=work_id, steam_app_id='1245620', country=country,
                    current={'currency': currency, 'amountInt': amount}, payload={}, refresh_after=now()+timedelta(hours=1)))
            db.add(MetadataSnapshot(provider='igdb', kind='game', external_id='101', entity_id=work_id,
                                    payload={'homepage': 'https://example.test/first'}))
            db.add(MetadataSnapshot(provider='steam', kind='game_achievement_job', external_id=str(work_id),
                                    entity_id=work_id, expires_at=now()+timedelta(hours=1),
                                    coverage={'state':'complete','complete':True}))
        with (
            patch.object(GameMetadata, 'ensure', AsyncMock(return_value=({'primary_ready': True}, False))),
            patch('core.game_background.observe_work', AsyncMock()),
            patch.object(game_read_model, 'enabled', return_value=True),
            patch.object(settings, 'itad_api_key', 'fixture-itad-key'),
        ):
            await self.client.get(path)
            before = (await self.client.get(path)).raise_for_status().json()
            child_statements = []
            def capture_children(conn, cursor, statement, params, context, executemany):
                child_statements.append(statement)
            event.listen(self.engine.sync_engine, 'before_cursor_execute', capture_children)
            try:
                fallback = await self.detail_read(work_id, 'children')
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', capture_children)
            self.assertTrue(before['has_game_children'])
            self.assertNotIn('game_dlc',before)
            self.assertEqual((before['entry']['notes'], before['game_state']['pinned_banner']), ('owner only', pin))
            self.assertEqual(before['game_state']['pinned_banner_artwork_id'], artwork_id)
            self.assertTrue(before['favorite'])
            self.assertEqual(before['game_state']['achievements']['exact_count'], 1)
            self.assertEqual([(price['country'], price['current']['currency']) for price in before['prices']], [('DE', 'EUR')])
            self.assertEqual([(row['id'], row['score'], row['status_label']) for row in before['friends']],
                             [(friend_id, 8, 'On rotation')])
            self.assertNotIn('friend private', str(before))
            self.assertEqual([row['id'] for row in fallback['results']], [self.child, self.dlc])
            achievements = before['game_achievement_catalogue']
            self.assertEqual(achievements['catalogue'], {'work_id': work_id, 'steam_app_id': '1245620',
                'availability': 'complete', 'total': 3, 'definitions_available': True})
            self.assertFalse(achievements['status']['pending'])
            self.maxDiff = None
            counts = {False: [], True: []}
            read_inputs = game_read_model.read_inputs

            async def read_without_document(*args, **kwargs):
                return (await read_inputs(*args, **kwargs))._replace(document=None)

            for enabled in counts:
                def capture(conn, cursor, statement, params, context, executemany):
                    counts[enabled].append(statement)

                event.listen(self.engine.sync_engine, 'before_cursor_execute', capture)
                try:
                    with patch.object(game_read_model, 'read_inputs', read_inputs if enabled else read_without_document):
                        self.assertEqual((await self.client.get(path)).raise_for_status().json(), before)
                finally:
                    event.remove(self.engine.sync_engine, 'before_cursor_execute', capture)
            self.assertLess(len(counts[True]), len(counts[False]))
            inputs = [s for s in counts[True] if 'read_model_documents' in s and
                      'catalogue_identities' in s and 'catalogue_entities' in s]
            self.assertEqual(len(inputs), 1)
            for field in ('game_entries.notes', 'game_child_states.start_date', 'game_favorites',
                          'game_achievement_unlocks', 'catalogue_steam_prices', 'follows.follower_id'):
                self.assertEqual([s for s in counts[True] if field in s], inputs, field)
            self.assertFalse(any('characters_complete' in s or '!~*' in s for s in counts[True]))
            # Reviewed shared editions join a verified IMDb binding subquery.
            # Only a standalone identity lookup would repeat the overview read.
            self.assertFalse(any(s.lstrip().startswith('SELECT catalogue_identities.external_id') for s in counts[True]))
            print(f'Warm game detail statements: live={len(counts[False])}, prepared={len(counts[True])}')
            print(f'Warm game detail and on-demand DLC statements: overview={len(counts[True])}, section={len(child_statements)}')
            statements = []
            def capture_legacy(conn, cursor, statement, params, context, executemany):
                statements.append(statement)
            event.listen(self.engine.sync_engine, 'before_cursor_execute', capture_legacy)
            try:
                legacy = await self.detail_read(work_id, 'achievement-catalogue', include_store='true')
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', capture_legacy)
            self.assertEqual(legacy['catalogue'], achievements['catalogue'])
            self.assertGreater(len(statements), 0)
            print(f'Warm game detail and achievement summary statements: split={len(counts[True])+len(statements)}, combined={len(counts[True])}')
            with patch('core.media_details._work_credits', side_effect=AssertionError('Rebuilt warm credits')):
                warm = (await self.client.get(path)).raise_for_status().json()
                self.assertEqual(warm, before)
                self.viewer = self.other
                other = (await self.client.get(path)).raise_for_status().json()
                self.assertIsNone(other['entry'])
                self.assertIsNone(other['game_state']['pinned_banner'])
                self.assertNotIn('pinned_banner_artwork_id', other['game_state'])
                self.assertFalse(other['favorite'])
                self.assertEqual(other['game_state']['achievements']['exact_count'], 0)
                self.assertEqual([(price['country'], price['current']['currency']) for price in other['prices']], [('US', 'USD')])
                self.assertEqual(other['game_achievement_catalogue'], achievements)
                self.viewer = None
                self.assertEqual((await self.client.get(path)).status_code, 403)
            self.viewer = self.user
            async with self.Session.begin() as db:
                profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == friend_id))
                profile.privacy_level = PrivacyLevel.private
            self.assertEqual((await self.client.get(path)).raise_for_status().json()['friends'], [])
            async with self.Session.begin() as db:
                snapshot = await db.scalar(select(MetadataSnapshot).where(
                    MetadataSnapshot.entity_id == work_id, MetadataSnapshot.provider == 'igdb'))
                snapshot.payload = {'homepage': 'https://example.test/corrected'}
            async with self.Session() as db:
                self.assertIsNone(await read_document(db, game_read_model.key(work_id), allow_stale=False))
            corrected = (await self.client.get(path)).raise_for_status().json()
            self.assertIn('https://example.test/corrected', {row['url'] for row in corrected['sources']})
            async with self.Session() as db:
                document = await read_document(db, game_read_model.key(work_id), allow_stale=False)
                self.assertEqual(document.revision, 2)
                self.assertNotIn('entry', document.payload)
            from core.game_source_cache import SCHEMA_VERSION
            async with self.Session.begin() as db:
                db.add(CatalogueIdentity(entity_id=work_id, namespace='igdb.game', external_id='101', source='igdb'))
                db.add(MetadataSnapshot(provider='igdb', kind='game_newer_editions', external_id=f'{SCHEMA_VERSION}:101',
                    payload={'rows': []}, fetched_at=now(), expires_at=now()+timedelta(days=7)))
            ready = (await self.client.get(path)).raise_for_status().json()
            self.assertEqual(ready['game_newer_editions'], {'editions': [], 'status': {'state': 'ready'}})
            self.assertTrue(ready['has_game_children'])
            self.assertNotIn('game_character_status', ready)
            async with self.Session.begin() as db:
                edition = CatalogueEntity(kind='game', name='Recorded Remake', image_url='https://example.test/remake.jpg')
                db.add(edition)
                await db.flush()
                edition_id = edition.id
                db.add(CatalogueIdentity(entity_id=edition_id, namespace='igdb.game', external_id='102', source='igdb'))
                observation = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind == 'game_newer_editions'))
                observation.payload = {'rows': [{'native': '101', 'year': 2000}, {'native': '102', 'year': 2024}]}
            editions = (await self.client.get(path)).raise_for_status().json()['game_newer_editions']
            self.assertEqual(editions['editions'], [{'id': edition_id, 'title': 'Recorded Remake', 'year': 2024,
                                                    'poster': 'https://example.test/remake.jpg'}])

            async def current():
                async with self.Session() as db:
                    return await read_document(db, game_read_model.key(work_id), allow_stale=False)

            async with self.Session.begin() as db:
                child = await db.get(CatalogueEntity,self.child)
                child.description = 'Corrected expansion synopsis'
            self.assertIsNone(await current())
            self.assertEqual((await self.detail_read(work_id,'children'))['results'][0]['overview'],'Corrected expansion synopsis')
            self.assertTrue((await self.client.get(path)).raise_for_status().json()['has_game_children'])
            await self.client.patch(f'/tracking/games/children/{self.child}',json={'status':'completed','score':8})
            owned = (await self.detail_read(work_id,'children'))['results'][0]
            self.assertEqual(owned['entry']['score'],8)
            self.viewer = self.other
            other = (await self.detail_read(work_id,'children'))['results'][0]
            self.assertIsNone(other['entry'])
            self.viewer = self.user
            self.assertNotIn('dlc',(await current()).payload)

            async with self.Session.begin() as db:
                dlc = await db.get(CatalogueEntity,self.dlc)
                dlc.name = 'Soundtrack pack'
            self.assertIsNone(await current())
            self.assertTrue((await self.client.get(path)).raise_for_status().json()['has_game_children'])
            async with self.Session.begin() as db:
                # Another active parent makes the remaining expansion ambiguous.
                db.add(CatalogueRelationship(source_id=self.child, target_id=self.unknown, relation='expansion', provider='igdb'))
            self.assertIsNone(await current())
            self.assertFalse((await self.client.get(path)).raise_for_status().json()['has_game_children'])
            self.assertFalse((await current()).payload['has_game_children'])
            async def remove_edge_during_ensure(*args, **kwargs):
                async with self.Session.begin() as db:
                    edge = await db.scalar(select(CatalogueRelationship).where(
                        CatalogueRelationship.source_id==self.child, CatalogueRelationship.target_id==self.unknown))
                    await db.delete(edge)
                self.assertIsNone(await current())
                return {'primary_ready':True}, False

            with patch.object(GameMetadata, 'ensure', side_effect=remove_edge_during_ensure):
                self.assertTrue((await self.client.get(path)).raise_for_status().json()['has_game_children'])

    async def publish_edition(self):
        providers = CatalogueProviders()
        providers.igdb = AsyncMock(return_value=[enhanced()])
        doc, _ = await providers._detail('igdb', 'game', 334254, primary_only=True)
        self.assertIn('bundles.external_games.uid', providers.igdb.call_args.args[1])
        async with self.Session() as db:
            work = await catalogue.ingest_document(db, doc, 'igdb')
            await db.commit()
            return work.id

    async def test_public_bundle_url_uses_edition_completion_estimates(self):
        await self.install_read_model()
        from unittest.mock import patch
        from core import steam_sync
        from core.game_edition_sources import BUNDLE_ALIAS
        from core.game_metadata import GameMetadata
        from sqlalchemy import select

        edition = enhanced()
        other = {'id':98077,'name':'Premium Edition','game_type':{'id':3},'version_parent':1020}
        providers = CatalogueProviders()
        providers.igdb = AsyncMock(side_effect=[[edition], [], [edition, other]])
        doc, _ = await providers._detail('igdb','game',334254)
        async with self.Session() as db:
            work = await catalogue.ingest_document(db,doc,'igdb')
            work_id = work.id
            original = await catalogue.resolve_identity(db,'igdb.game','1020')
            original = await db.get(CatalogueEntity,original.entity_id)
            catalogue.merge_fields(original,{'attributes':{'completion_estimates':{
                'source':'igdb','source_game_id':'1020','main_story_seconds':7200,
            }}},'igdb')
            bundle = work.attributes[BUNDLE_ALIAS]['work_id']
            await db.commit()
        with (
            patch.object(GameMetadata,'ensure',AsyncMock(return_value=({'primary_ready':True},False))),
            patch('core.game_background.observe_work',AsyncMock()),
        ):
            result = await self.client.get(f'/catalogue/entities/{work_id}/details')
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['subject']['catalogue_id'],bundle)
        self.assertEqual(result.json()['completion_estimates']['main_story_seconds'],7200)

        state = SimpleNamespace(user_id=self.user.id, timezone='UTC', checkpoints={}, auto_add_games=False,
                                sync_playtime=True,sync_achievements=False)
        async with self.Session() as db:
            await steam_sync.apply_games(db,state,[{'app_id':APP,'name':edition['name'],'playtime_minutes':120,
                'last_played':0,'poster':None,'release_date':None}],[APP],initial=True)
            self.assertEqual(list(await db.scalars(select(GameEntry.work_id).where(
                GameEntry.user_id==self.user.id))),[bundle])
            self.assertEqual(state.checkpoints[APP]['work_id'],bundle)
            # A backup or an old client can still save to the edition ID.
            # Its owner must keep access, even after public consolidation.
            db.add(GameEntry(user_id=self.user.id,work_id=work_id,status='played'))
            await db.commit()
        with (
            patch.object(GameMetadata,'ensure',AsyncMock(return_value=({'primary_ready':True},False))),
            patch('core.game_background.observe_work',AsyncMock()),
        ):
            private = await self.client.get(f'/catalogue/entities/{work_id}/details')
        self.assertEqual(private.json()['subject']['catalogue_id'],work_id)

    async def detail_read(self, work, endpoint, **params):
        response = await self.client.get(f'/tracking/games/works/{work}/{endpoint}', params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_empty_edition_estimates_queue_and_reuse_original_then_yield_to_direct_data(self):
        work = await self.publish_edition()
        edition_source = SimpleNamespace(igdb=AsyncMock(return_value=[{'id': 1, 'game_id': 334254, 'count': 1}]))
        service = GameTimeToBeat(self.Session, source=edition_source)
        self.assertTrue((await self.detail_read(work, 'time-to-beat'))['status']['pending'])
        self.assertEqual(await service.run(work), 'ready')
        self.assertTrue((await self.detail_read(work, 'time-to-beat'))['status']['pending'])
        async with self.Session() as db:
            identity = await catalogue.resolve_identity(db, 'igdb.game', '1020')
            original = identity.entity_id
        edition_source.igdb.return_value = [{'id': 2, 'game_id': 1020, 'normally': 7200, 'count': 10}]
        self.assertEqual(await service.run(original), 'ready')
        result = await self.detail_read(work, 'time-to-beat')
        self.assertTrue(result['status']['complete'])
        self.assertEqual((result['estimates']['source_game_id'], result['estimates']['main_sides_seconds']), ('1020', 7200))

        async with self.Session() as db:
            edition = await db.get(CatalogueEntity, work)
            self.assertIsNone(edition.attributes['completion_estimates']['main_sides_seconds'])
            estimate_job = await db.scalar(snapshot(ESTIMATE_JOB, work))
            estimate_job.next_attempt_at = now()
            await db.commit()
        edition_source.igdb.return_value = [{'id': 1, 'game_id': 334254, 'hastily': 3600}]
        self.assertEqual(await service.run(work), 'ready')
        result = await self.detail_read(work, 'time-to-beat')
        self.assertEqual((result['estimates']['source_game_id'], result['estimates']['main_story_seconds']), ('334254', 3600))
        self.assertIsNone(result['estimates']['main_sides_seconds'])

    async def test_regular_bundle_member_resolves_steam_owner(self):
        raw = {
            'id': 81348, 'name': 'LiEat: The Lie-Eating Dragon & the Azure Dreameater',
            'game_type': {'type': 'Main Game'},
            'bundles': [{
                'id': 35132, 'name': 'LiEat', 'game_type': {'type': 'Bundle'},
                'external_games': [{'uid': '373770',
                    'url': 'https://store.steampowered.com/app/373770',
                    'external_game_source': {'name': 'Steam'}}],
            }],
        }
        providers = CatalogueProviders()
        providers.igdb = AsyncMock(return_value=[raw])
        doc, _ = await providers._detail('igdb', 'game', 81348, primary_only=True)
        async with self.Session() as db:
            work = await catalogue.ingest_document(db, doc, 'igdb')
            await db.commit()
            owner, app = await steam_store(db, work)
            bundle_count = await db.scalar(
                select(CatalogueEntity.id).where(CatalogueEntity.attributes['game_class'].astext == 'bundle')
            )
        self.assertEqual(app, '373770')
        self.assertEqual(owner.id, work.id)
        self.assertIsNone(bundle_count)

    async def test_store_sections_share_the_bundle_app_and_preserve_import_routing(self):
        await self.install_read_model()
        work_id = await self.publish_edition()
        async with self.Session() as db:
            work = await db.get(CatalogueEntity, work_id)
            owner, app = await steam_store(db, work)
            self.assertEqual(app, APP)
            self.assertNotEqual(owner.id, work_id)
            owner_id = owner.id
            self.assertEqual(await work_map(db, [APP]), {APP: owner_id})
            catalogue.merge_fields(owner, {'attributes': {
                'game_info': {'steam_app_id': APP, 'requirements': {'minimum': [{'value': '8 GB'}]}},
                'game_ratings': {'steam_app_id': APP, 'all_time': {'total': 10}},
                'achievement_catalogue': {'steam_app_id': APP, 'status': 'complete', 'total': 1, 'definitions_complete': True},
            }}, 'steam')
            db.add(SteamPriceSnapshot(work_id=owner_id, steam_app_id=APP, country='DE', payload={},
                                     current={'currency': 'EUR', 'amountInt': 2999}, url=STORE_URL))
            achievement = GameAchievement(work_id=owner_id, app_id=APP, api_name='WIN', name='Win', active=True)
            db.add_all([achievement, GameEntry(user_id=self.viewer.id, work_id=owner_id, status='playing')])
            await db.flush()
            db.add(GameAchievementUnlock(user_id=self.viewer.id, work_id=owner_id, achievement_id=achievement.id))
            await db.commit()

        self.assertEqual((await self.detail_read(work_id, 'info'))['info']['steam_app_id'], APP)
        self.assertEqual((await self.detail_read(work_id, 'ratings'))['ratings']['all_time']['total'], 10)
        self.assertEqual((await self.detail_read(work_id, 'offers', country='DE'))['offers'][0]['steam_app_id'], APP)
        self.assertIsNone((await self.detail_read(work_id, 'achievement-catalogue'))['catalogue']['total'])
        self.assertEqual((await self.detail_read(work_id, 'achievements'))['results'], [])
        self.assertEqual((await self.detail_read(work_id, 'achievement-catalogue', include_store='true'))['catalogue']['total'], 1)
        from core.game_metadata import GameMetadata
        with (
            patch.object(GameMetadata, 'ensure', AsyncMock(return_value=({'primary_ready':True}, False))),
            patch('core.game_background.observe_work', AsyncMock()),
        ):
            detail = (await self.client.get(f'/catalogue/entities/{work_id}/details')).raise_for_status().json()
        self.assertEqual(detail['game_achievement_catalogue']['catalogue'],
                         {'work_id':work_id,'steam_app_id':APP,'total':1,'availability':'complete','definitions_available':True})
        page = await self.detail_read(work_id, 'achievements', include_store='true')
        self.assertEqual(page['achievement_catalogue']['catalogue'],detail['game_achievement_catalogue']['catalogue'])
        self.assertIn('pending',page['achievement_catalogue']['status'])
        later = await self.detail_read(work_id, 'achievements', include_store='true', offset=1)
        self.assertIsNone(later['achievement_catalogue'])
        self.assertEqual(later['steam_app_id'], APP)
        public_row = page['results'][0]
        self.assertEqual(public_row['app_id'], APP)
        self.assertFalse(public_row['unlocked'])
        self.assertTrue((await self.detail_read(owner_id, 'achievements'))['results'][0]['unlocked'])
        async with self.Session() as db:
            from core.media_details import game_primary_details
            work = await db.get(CatalogueEntity, work_id)
            primary = await game_primary_details(db, work)
            self.assertIn({'name': 'Steam', 'url': STORE_URL}, primary['sources'])
            self.assertEqual(primary['steam_app_id'], APP)
            db.add(CatalogueIdentity(entity_id=work_id, namespace='steam.app', external_id='42', source='igdb'))
            await db.commit()
            self.assertEqual(await steam_store(db, work), (work, '42'))
            self.assertEqual(await work_map(db, [APP]), {APP: owner_id})

    async def test_warm_preupgrade_metadata_is_queued_once_for_edition_evidence(self):
        from core.catalogue_normalize import GAME_ARTWORK_VERSION
        from core.game_release_dates import VERSION

        stamp = now()
        async with self.Session() as db:
            work = await db.get(CatalogueEntity, self.base)
            work.attributes = {'game_class': 'expanded_game', 'igdb_id': '334254'}
            db.add_all([
                CatalogueIdentity(entity_id=work.id, namespace='igdb.game', external_id='334254', source='igdb'),
                MetadataSnapshot(provider='igdb', kind='game', external_id='334254', entity_id=work.id,
                    fetched_at=stamp, expires_at=stamp + timedelta(days=5),
                    coverage={'primary_complete': True, 'characters_complete': True,
                              'release_precision_version': VERSION, 'artwork_policy_version': GAME_ARTWORK_VERSION}),
            ])
            await db.commit()
            _, state = await request_metadata(db, work)
            await db.commit()
            self.assertTrue(state['primary_ready'])
            self.assertTrue(state['pending'])
            _, state = await request_metadata(db, work)
            self.assertTrue(state['pending'])
