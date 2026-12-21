"""Use only the explicit disposable catalogue DB, with a private schema per test."""

import asyncio
import importlib
import os
import unittest
import uuid
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from models import Base
from models.catalogue import (
    CatalogueEntity,
    CatalogueCredit,
    CatalogueLegacyLink,
    MetadataSnapshot,
    BookEdition,
    CharacterAppearance,
    SteamPriceSnapshot,
    CatalogueRelationship,
    CharacterPerformance,
)
from models.media import Media
from models.show import Show
from models.base import MediaType
from core import catalogue
from core.catalogue_providers import ProviderError
from core.catalogue_normalize import (
    entity,
    normalize_igdb,
    normalize_rawg,
    normalize_hardcover,
    normalize_tvdb,
    normalize_tmdb,
)
from test_catalogue_providers import fixture

URL = os.getenv("CATALOGUE_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "Requires disposable catalogue PostgreSQL")
class CatalogueDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if ":55449/catalogue_test" not in URL:
            raise RuntimeError("Refusing non-disposable catalogue DB")
        self.schema = "catalogue_test_" + uuid.uuid4().hex
        self.admin = create_async_engine(URL)
        async with self.admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.engine = create_async_engine(
            URL, connect_args={"server_settings": {"search_path": self.schema}}
        )
        wanted = [
            t
            for t in Base.metadata.sorted_tables
            if t.name
            in (
                "users",
                "media",
                "shows",
                "title_credits",
                "watch_events",
                "lists",
                "list_items",
                "tracked_entries",
            )
        ]

        def setup(conn):
            Base.metadata.create_all(conn, tables=wanted)
            with Operations.context(MigrationContext.configure(conn)):
                importlib.import_module(
                    "migrations.versions.mt036_catalogue_foundation"
                ).upgrade()
                importlib.import_module(
                    "migrations.versions.mt037_catalogue_reference_integrity"
                ).upgrade()
                importlib.import_module(
                    "migrations.versions.mt038_openlibrary_identities"
                ).upgrade()
                importlib.import_module("migrations.versions.mt041_actor_role_artwork").upgrade()
                importlib.import_module("migrations.versions.mt042_screen_characters").upgrade()
                importlib.import_module("migrations.versions.mt045_verified_person_aliases").upgrade()
                importlib.import_module("migrations.versions.mt048_principal_credits").upgrade()
                importlib.import_module("migrations.versions.mt049_verified_company_aliases").upgrade()
                importlib.import_module("migrations.versions.mt050_contributor_search").upgrade()
                importlib.import_module("migrations.versions.mt060_wikidata_credit_identities").upgrade()
                importlib.import_module("migrations.versions.mt061_game_contributor_search").upgrade()
                importlib.import_module("migrations.versions.mt063_game_imdb_identity").upgrade()
                importlib.import_module("migrations.versions.mt064_game_credit_participation").upgrade()
                importlib.import_module("migrations.versions.mt065_person_credit_scope").upgrade()
                importlib.import_module("migrations.versions.mt070_game_mapping_index").upgrade()
                importlib.import_module("migrations.versions.mt080_game_background_runner").upgrade()
                importlib.import_module("migrations.versions.mt093_playable_bundles").upgrade()
                importlib.import_module("migrations.versions.mt128_game_refresh_observations").upgrade()
                importlib.import_module("migrations.versions.mt129_regional_offer_deadline").upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(setup)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()
        async with self.admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        await self.admin.dispose()

    async def test_verified_game_credit_identity_and_performance_are_idempotent_and_domain_scoped(self):
        from core.game_credit_sources import project
        from test_game_credit_sources import actor, claim, game, item, snak, voice
        from models.catalogue import ScreenCharacter
        raw=game();raw['claims']['P725']=[voice(qualifiers={'P453':[snak('Q300')],'P407':[snak('Q1860')]})]
        doc=project(raw,{'Q200':actor(),'Q300':item('Q300','Character'),
            'Q1860':item('Q1860','English',{'P424':[claim('en')]})},10,'game')
        async with self.Session() as db:
            film=await catalogue.ingest_document(db,normalize_tmdb({'id':42,'title':'Film',
                'credits':{'cast':[{'id':123,'name':'Existing actor','character':'Film character'}]}},'movie'),'tmdb')
            original=await catalogue.ingest_document(db,normalize_igdb({'id':10,'name':'Original game',
                'game_type':{'id':0}}),'igdb')
            work=await catalogue.ingest_document(db,doc,'wikidata')
            await catalogue.ingest_document(db,doc,'wikidata')
            self.assertEqual(work.id,original.id);self.assertEqual(work.name,'Original game')
            person=await catalogue.resolve_identity(db,'tmdb.person','123')
            self.assertEqual((await catalogue.resolve_identity(db,'wikidata.item','Q200')).entity_id,person.entity_id)
            self.assertEqual((await catalogue.resolve_identity(db,'imdb.person','nm123')).entity_id,person.entity_id)
            self.assertEqual((await db.get(CatalogueEntity,person.entity_id)).name,'Existing actor')
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueCredit)),2)
            performance=await db.scalar(select(CharacterPerformance))
            self.assertEqual((performance.work_id,performance.language,performance.source),(work.id,'en','wikidata'))
            credit=await db.get(CatalogueCredit,performance.credit_id)
            self.assertIsNone(credit.screen_character_id);self.assertEqual(credit.role,'voice_actor')
            self.assertNotEqual(credit.work_id,film.id)
            self.assertEqual(await db.scalar(select(func.count()).select_from(ScreenCharacter)),1)
            await db.commit()
            bad=deepcopy(doc);bad['performances'][0]['character_identity']['external_id']='Q999'
            with self.assertRaises(catalogue.IdentityConflict):
                async with db.begin_nested():await catalogue.ingest_document(db,bad,'wikidata')
            self.assertEqual(await db.scalar(select(func.count()).select_from(CharacterPerformance)),1)

    async def test_game_performance_refresh_replaces_only_its_automatic_links(self):
        from core.game_credit_sources import project
        from test_game_credit_sources import actor, game, item, snak, voice
        raw=game();raw['claims']['P725']=[voice(qualifiers={'P453':[snak('Q300')]})]
        items={'Q200':actor(),'Q300':item('Q300','First'),'Q301':item('Q301','Second')}
        async with self.Session() as db:
            doc=project(raw,items,10,'game');await catalogue.ingest_document(db,doc,'wikidata')
            first=await db.scalar(select(CharacterPerformance));first_id=first.id
            await catalogue.ingest_document(db,doc,'wikidata')
            self.assertEqual((await db.scalar(select(CharacterPerformance))).id,first_id)
            raw['claims']['P725'][0]['qualifiers']['P453']=[snak('Q301')]
            await catalogue.ingest_document(db,project(raw,items,10,'game'),'wikidata')
            second=await db.scalar(select(CharacterPerformance))
            self.assertNotEqual(second.appearance_id,first.appearance_id)
            await catalogue.link_performance(db,second.credit_id,second.appearance_id)
            self.assertEqual((await db.get(CharacterPerformance,second.id)).source,'reviewed')
            raw['claims']['P725'][0]['qualifiers']['P453']=[snak('Q300')]
            await catalogue.ingest_document(db,project(raw,items,10,'game'),'wikidata')
            self.assertEqual(await db.scalar(select(func.count()).select_from(CharacterPerformance)),2)
            raw['claims']['P725'][0]['qualifiers']={}
            await catalogue.ingest_document(db,project(raw,items,10,'game'),'wikidata')
            rows=list(await db.scalars(select(CharacterPerformance)))
            self.assertEqual([(row.id,row.source) for row in rows],[(second.id,'reviewed')])
            self.assertIsNone((await db.get(CatalogueCredit,second.credit_id)).character_label)

    async def test_game_cast_projection_uses_its_character_graph_and_retires_explicitly_deprecated_claims(self):
        from core.game_credit_sources import project
        from core.media_details import work_details
        from test_game_credit_sources import actor, claim, game, item, snak, voice
        raw=game();raw['claims']['P725']=[voice(qualifiers={'P453':[snak('Q300')]})]
        raw['claims']['P674']=[claim('Q301')]
        items={'Q200':actor(),'Q300':item('Q300','Voiced'),'Q301':item('Q301','Silent')}
        async with self.Session() as db:
            film=await catalogue.ingest_document(db,normalize_tmdb({'id':42,'title':'Film',
                'credits':{'cast':[{'id':123,'name':'Actor','character':'Unrelated film role'}]}},'movie'),'tmdb')
            film_credit=await db.scalar(select(CatalogueCredit).where(CatalogueCredit.work_id==film.id))
            film_credit.character_image_url='https://example.test/film-character.jpg'
            work=await catalogue.ingest_document(db,project(raw,items,10,'game'),'wikidata')
            data=await work_details(db,work)
            cast=[person for person in data['people'] if person['kind']=='actor']
            self.assertEqual(len(cast),1);self.assertEqual(cast[0]['characters'],['Voiced'])
            self.assertEqual(cast[0]['character_images'],[])
            self.assertEqual(cast[0]['performances'][0]['language'],'')
            silent=next(row for row in data['game_characters'] if row['name']=='Silent')
            self.assertEqual(silent['performers'],[])
            character_id=(await catalogue.resolve_identity(db,'wikidata.item','Q300')).entity_id
            character=await db.get(CatalogueEntity,character_id)
            character.image_url='https://example.test/reviewed-game-character.jpg'
            await db.flush()
            data=await work_details(db,work)
            self.assertEqual(data['people'][0]['character_image'],character.image_url)
            raw['claims']['P725'][0]['rank']='deprecated'
            stale=deepcopy(project({**raw,'claims':{**raw['claims'],'P725':[voice(qualifiers={'P453':[snak('Q300')]})]}},items,10,'game'))
            raw['lastrevid']+=1
            await catalogue.ingest_document(db,project(raw,items,10,'game'),'wikidata')
            await catalogue.ingest_document(db,stale,'wikidata')
            data=await work_details(db,work)
            self.assertEqual(data['people'],[])
            self.assertTrue(all(not row['performers'] for row in data['game_characters']))
            # Source evidence and manual associations remain stored, not erased.
            self.assertEqual(await db.scalar(select(func.count()).select_from(CharacterPerformance)),1)

    async def test_game_credit_projection_preserves_performance_language_scope_and_all_crew_jobs(self):
        from core.media_details import work_details
        async with self.Session() as db:
            work=CatalogueEntity(kind='game',name='Language fixture',attributes={'languages':['English']})
            actor=CatalogueEntity(kind='person',name='Shared performer')
            crew=CatalogueEntity(kind='person',name='Shared composer')
            db.add_all([work,actor,crew]);await db.flush()
            for position,(provider,languages,character) in enumerate([
                    ('wikidata',['en'],'English role'),('imdb',[],'Unlabelled role'),('wikidata',['de'],'German role')]):
                db.add(CatalogueCredit(work_id=work.id,contributor_id=actor.id,provider=provider,
                    source_key=f'performance-{position}',role='voice_actor',role_label='Voice actor',position=position,
                    attributes={'languages':languages,'game_role':{'characters':[character],
                        'voice':True if languages else None,'credited_as':'English alias' if position==0 else None,
                        'uncredited':True if position==1 else None}}))
            for position in range(12):
                db.add(CatalogueCredit(work_id=work.id,contributor_id=crew.id,provider='imdb',
                    source_key=f'job-{position}',role='music_department',role_label=f'Job {position}',position=position,
                    attributes={'game_role':{'jobs':[f'composer: expansion {position}']}}))
            await db.flush()
            data=await work_details(db,work,extras=False)
            performer=next(row for row in data['people'] if row['id']==actor.id)
            performances=performer['credit_performances']
            self.assertEqual([(row['source'],row['languages'],row['characters']) for row in performances],[
                ('wikidata',['en'],['English role']),('wikidata',['de'],['German role'])])
            self.assertEqual(performances[0]['credited_as'],'English alias')
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueCredit).where(CatalogueCredit.work_id==work.id)),15)
            self.assertIsNone(performances[1]['uncredited'])
            composer=next(row for row in data['people'] if row['id']==crew.id)
            self.assertEqual(composer['roles'],[f'Job {position}' for position in range(12)])
            self.assertEqual(composer['jobs'],[f'composer: expansion {position}' for position in range(12)])

    async def test_wikidata_person_bridge_keeps_credit_history_and_rejects_conflicting_native_ids(self):
        from core.game_credit_sources import record
        from test_game_credit_sources import actor, item
        async with self.Session() as db:
            alias=await catalogue.upsert_entity(db,record(item('Q200','Game actor'),'person'),'wikidata')
            film=await catalogue.ingest_document(db,normalize_tmdb({'id':42,'title':'Film',
                'credits':{'cast':[{'id':123,'name':'Film actor','character':'Role'}]}},'movie'),'tmdb')
            native=(await catalogue.resolve_identity(db,'tmdb.person','123')).entity_id
            merged=await catalogue.upsert_entity(db,record(actor(),'person'),'wikidata')
            self.assertEqual(merged.id,native);self.assertEqual(alias.canonical_person_id,native)
            self.assertEqual((await catalogue.resolve_identity(db,'wikidata.item','Q200')).entity_id,native)
            self.assertEqual((await db.scalar(select(CatalogueCredit).where(CatalogueCredit.work_id==film.id))).contributor_id,native)
            conflict=await catalogue.upsert_entity(db,{'kind':'person','name':'Other',
                'identities':[{'namespace':'wikidata.item','external_id':'Q201'},
                    {'namespace':'tmdb.person','external_id':'999'}]},'wikidata')
            values=record(actor('Q201'),'person')
            # Explicitly contradictory same-provider IDs are not repaired by name.
            values['identities']=[{'namespace':'wikidata.item','external_id':'Q201'},
                {'namespace':'tmdb.person','external_id':'123'}]
            with self.assertRaises(catalogue.IdentityConflict):
                async with db.begin_nested():await catalogue.upsert_entity(db,values,'wikidata')
            self.assertEqual((await catalogue.resolve_identity(db,'tmdb.person','999')).entity_id,conflict.id)

    async def test_wikidata_identity_migration_preserves_database_kind_and_identifier_checks(self):
        from models.catalogue import CatalogueIdentity
        async with self.Session() as db:
            person=CatalogueEntity(kind='person',name='Person');work=CatalogueEntity(kind='game',name='Game')
            db.add_all([person,work]);await db.flush()
            for entity_id,namespace,native in ((person.id,'wikidata.item','Q0'),(person.id,'wikidata.item','q10'),
                (work.id,'imdb.person','nm10'),(person.id,'imdb.person','bad')):
                with self.assertRaises(IntegrityError):
                    async with db.begin_nested():
                        db.add(CatalogueIdentity(entity_id=entity_id,namespace=namespace,external_id=native,source='test'))
                        await db.flush()
            await catalogue.bind_identity(db,person.id,'wikidata.item','Q10','wikidata')
            await catalogue.bind_identity(db,work.id,'wikidata.item','Q20','wikidata')
            await db.commit()

    async def test_wikidata_identity_migration_empty_downgrade_and_reupgrade(self):
        migration=importlib.import_module('migrations.versions.mt060_wikidata_credit_identities')
        imdb=importlib.import_module('migrations.versions.mt063_game_imdb_identity')
        def run(conn,operation):
            with Operations.context(MigrationContext.configure(conn)):operation()
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda conn:run(conn,imdb.downgrade))
            await conn.run_sync(lambda conn:run(conn,migration.downgrade))
            await conn.run_sync(lambda conn:run(conn,migration.upgrade))
            await conn.run_sync(lambda conn:run(conn,imdb.upgrade))
        async with self.Session() as db:
            person=CatalogueEntity(kind='person',name='Person');db.add(person);await db.flush()
            await catalogue.bind_identity(db,person.id,'wikidata.item','Q10','wikidata');await db.commit()

    async def test_character_fallback_from_unlisted_sequel_preserves_actor_and_title_priority(self):
        from core.statistics_actors import load_actors, actor_groups
        from core.screen_characters import character_detail
        from models.catalogue import ScreenCharacter
        async with self.Session() as db:
            works = []
            for id, person, role in ((1, 123, 'Tony Stark'), (2, 123, 'Tony Stark (voice)'),
                                     (3, 456, 'Tony Stark'), (4, 123, 'Sherlock Holmes')):
                works.append(await catalogue.ingest_document(db, normalize_tmdb({'id': id, 'title': f'Film {id}',
                    'credits': {'cast': [{'id': person, 'name': f'Actor {person}', 'character': role, 'credit_id': str(id)}]}}, 'movie'), 'tmdb'))
            credits = list(await db.scalars(select(CatalogueCredit).order_by(CatalogueCredit.id)))
            self.assertEqual(credits[0].screen_character_id, credits[1].screen_character_id)
            self.assertNotEqual(credits[0].screen_character_id, credits[2].screen_character_id)
            self.assertNotEqual(credits[0].screen_character_id, credits[3].screen_character_id)
            credits[1].character_image_url = 'https://example.test/sequel.jpg'
            credits[2].character_image_url = 'https://example.test/wrong-actor.jpg'
            credits[3].character_image_url = 'https://example.test/wrong-role.jpg'
            await db.flush()
            fact = {'key': 'one', 'name': 'Film 1', 'poster': 'https://example.test/poster.jpg', 'detail_media_id': 1,
                    'listed': True, 'entity_id': works[0].id, 'kind': 'movie', 'media': [], 'score': 8, 'minutes': 100, 'runtime_missing': 0}
            await load_actors(db, [fact])
            groups = actor_groups([fact])
            self.assertEqual(groups[0]['titles'], 1)
            self.assertEqual(groups[0]['top_titles'][0]['character_images'], ['https://example.test/sequel.jpg'])
            credits[0].character_image_url = 'https://example.test/local.jpg'
            await db.flush()
            await load_actors(db, [fact])
            self.assertEqual(actor_groups([fact])[0]['top_titles'][0]['character_images'],
                             ['https://example.test/local.jpg', 'https://example.test/sequel.jpg'])
            detail = await character_detail(db, credits[0].screen_character_id)
            self.assertEqual(len(detail['media']), 2)
            self.assertEqual(await db.scalar(select(func.count()).select_from(ScreenCharacter)), 3)

    async def test_character_projection_aliases_generic_roles_and_reclassified_credit(self):
        from core.screen_characters import project_characters
        async with self.Session() as db:
            works = []
            for id, role in ((1, 'Tony Stark / Iron Man'), (2, 'Iron Man'), (3, 'Self'), (4, 'Self')):
                works.append(await catalogue.ingest_document(db, normalize_tmdb({'id': id, 'title': f'Film {id}',
                    'credits': {'cast': [{'id': 123, 'name': 'Actor', 'character': role, 'credit_id': str(id)}]}}, 'movie'), 'tmdb'))
            first = await db.scalar(select(CatalogueCredit).where(CatalogueCredit.work_id == works[0].id))
            db.add(CatalogueCredit(work_id=works[0].id, contributor_id=first.contributor_id, provider='tvdb', source_key='role',
                                  role='actor', character_label='Iron Man'))
            await db.flush()
            await project_characters(db, works[0].id)
            await project_characters(db, works[1].id)
            await db.flush()
            credits = list(await db.scalars(select(CatalogueCredit).order_by(CatalogueCredit.id)))
            self.assertEqual(first.screen_character_id, credits[-1].screen_character_id)
            # An existing exact role remains separate when a compound role is ambiguous.
            self.assertNotEqual(credits[2].screen_character_id, credits[3].screen_character_id)
            document = normalize_tmdb({'id': 1, 'title': 'Film', 'credits': {'crew': [
                {'id': 123, 'name': 'Actor', 'job': 'Director', 'department': 'Directing', 'credit_id': '1'}]}}, 'movie')
            await catalogue.ingest_document(db, document, 'tmdb')
            await db.refresh(first)
            self.assertEqual(first.role, 'director')
            self.assertIsNone(first.screen_character_id)

    async def test_character_database_rejects_wrong_actor_kind_role_and_work(self):
        from models.catalogue import ScreenCharacter
        async with self.Session() as db:
            person = CatalogueEntity(kind='person', name='Actor', attributes={})
            other = CatalogueEntity(kind='person', name='Other', attributes={})
            org = CatalogueEntity(kind='organization', name='Company', attributes={})
            game = CatalogueEntity(kind='game', name='Game', attributes={})
            movie = CatalogueEntity(kind='movie', name='Movie', attributes={})
            db.add_all([person, other, org, game, movie]); await db.flush()
            role = ScreenCharacter(actor_id=person.id, role_key='alice', name='Alice', aliases=['alice'])
            db.add(role); await db.flush()
            for work, actor, job in ((movie, other, 'actor'), (movie, person, 'director'), (game, person, 'actor')):
                with self.assertRaises(IntegrityError):
                    async with db.begin_nested():
                        db.add(CatalogueCredit(work_id=work.id, contributor_id=actor.id, provider='reviewed', source_key=job,
                                              role=job, screen_character_id=role.id))
                        await db.flush()
            with self.assertRaises(IntegrityError):
                async with db.begin_nested():
                    db.add(ScreenCharacter(actor_id=org.id, role_key='alice', name='Alice', aliases=[]))
                    await db.flush()

    async def test_tvmaze_backfill_is_bounded_retains_good_art_and_marks_retry(self):
        from types import SimpleNamespace
        from core.character_backfill import backfill_tvmaze_images, backfill_screen_characters
        from models.users import User
        from models.tracking import TrackedEntry
        from test_character_backfill import member
        async with self.Session() as db:
            await catalogue.ingest_document(db, normalize_tmdb({'id': 42, 'name': 'Show', 'imdb_id': 'tt123',
                'credits': {'cast': [{'id': 123, 'name': 'Actor', 'character': 'Alice', 'credit_id': '1'}]}}, 'series'), 'tmdb')
            user = User(email='character@example.test', username='character-test', api_key='fixture-only')
            media = Media(media_type=MediaType.series, title='Show', tmdb_id=42)
            db.add_all([user, media]); await db.flush()
            db.add(TrackedEntry(user_id=user.id, media_id=media.id, status='planning'))
            await db.commit()
            adapter = SimpleNamespace(http=SimpleNamespace(request=AsyncMock(side_effect=[
                {'id': 99, 'externals': {'imdb': 'tt123'}}, [member()]])))
            result = await backfill_tvmaze_images(db, adapter, limit=1)
            self.assertEqual(result, {'examined': 1, 'images': 1, 'failed': 0, 'unmatched': 0})
            enriched = await db.scalar(select(CatalogueCredit).where(CatalogueCredit.provider == 'tvmaze'))
            self.assertIsNotNone(enriched.screen_character_id)
            self.assertEqual((await backfill_tvmaze_images(db, adapter))['examined'], 0)
            adapter.http.request = AsyncMock(side_effect=ProviderError('unavailable'))
            self.assertEqual((await backfill_tvmaze_images(db, adapter, force=True))['failed'], 1)
            await db.refresh(enriched)
            self.assertEqual(enriched.character_image_url, 'https://example.test/role.jpg')
            self.assertEqual((await backfill_screen_characters(db))['examined'], 1)
            self.assertEqual((await backfill_screen_characters(db))['examined'], 0)

    async def test_tvdb_movie_role_artwork_and_verified_person_identity(self):
        from core.catalogue_normalize import normalize_tmdb, normalize_tvdb
        from core.statistics_actors import load_actors, actor_groups
        from models.catalogue import CatalogueCredit
        first = normalize_tmdb({"id": 42, "title": "Film", "credits": {"cast": [{"id": 123, "name": "Actor", "character": "Alice", "credit_id": "tmdb-role"}]}}, "movie")
        raw = {"id": 84, "name": "Film", "remoteIds": [{"sourceName": "TheMovieDB.com", "id": "42"}],
            "characters": [{"id": 1, "peopleId": 9, "personName": "Actor", "name": "Alice", "type": 3, "image": "https://artworks.thetvdb.com/role.jpg"}],
            "_people": {"9": {"id": 9, "remoteIds": [{"sourceName": "TheMovieDB.com", "id": "123"},
                {"sourceName": "IMDB", "id": "nm123"}]}}}
        async with self.Session() as db:
            work = await catalogue.ingest_document(db, first, "tmdb")
            enriched = await catalogue.ingest_document(db, normalize_tvdb(raw, "movie"), "tvdb")
            self.assertEqual(work.id, enriched.id)
            self.assertEqual((await catalogue.resolve_identity(db, "tvdb.movie", "84")).entity_id, work.id)
            self.assertEqual((await catalogue.resolve_identity(db, 'imdb.person', 'nm123')).entity_id,
                             (await catalogue.resolve_identity(db, 'tmdb.person', '123')).entity_id)
            raw["characters"][0]["image"] = None
            await catalogue.ingest_document(db, normalize_tvdb(raw, "movie"), "tvdb")
            await db.flush()
            credits = list((await db.scalars(select(CatalogueCredit).where(CatalogueCredit.work_id == work.id))).all())
            self.assertEqual(len({c.contributor_id for c in credits}), 1)
            self.assertEqual(next(c for c in credits if c.provider == "tvdb").character_image_url, "https://artworks.thetvdb.com/role.jpg")
            fact = {"key": "catalogue:42", "name": "Film", "poster": None, "detail_media_id": 42, "listed": True,
                    "entity_id": work.id, "kind": "movie", "media": [], "score": 8, "minutes": 100, "runtime_missing": 0}
            await load_actors(db, [fact])
            actors = actor_groups([fact])
            self.assertEqual((len(actors), actors[0]["titles"]), (1, 1))
            self.assertEqual(actors[0]["top_titles"][0]["character_image"], "https://artworks.thetvdb.com/role.jpg")

    async def test_country_batches_skip_ineligible_rows_before_limit(self):
        from core.country_backfill import backfill_catalogue_countries, backfill_legacy_countries
        from core.catalogue_providers import CatalogueProviders
        from unittest.mock import patch
        adapter = CatalogueProviders()
        adapter.tmdb_key, adapter.tvdb_key = 'configured-key', None
        adapter.detail = AsyncMock(return_value=(normalize_tmdb({'id':42, 'title':'Film', 'origin_country':['US']}, 'movie'), {}))
        async with self.Session() as db:
            unavailable = await catalogue.ingest_document(db, normalize_tvdb({'id':84, 'name':'Unavailable'}, 'movie'), 'tvdb')
            available = await catalogue.ingest_document(db, normalize_tmdb({'id':42, 'title':'Available'}, 'movie'), 'tmdb')
            legacy_unavailable = Media(title='TVDB only', media_type=MediaType.movie, tvdb_id=84)
            legacy_available = Media(title='TMDB film', media_type=MediaType.movie, tmdb_id=42)
            db.add_all([legacy_unavailable, legacy_available])
            await db.commit()
            result = await backfill_catalogue_countries(db, adapter, limit=1)
            self.assertEqual((result['examined'], result['recovered']), (1,1))
            self.assertEqual(available.attributes['countries'], ['US'])
            self.assertNotIn('country_backfill_attempted_at', unavailable.attributes)
            with patch('core.country_backfill.tmdb.get_movie', AsyncMock(return_value={'id':42, 'origin_country':['US']})) as fetch:
                result = await backfill_legacy_countries(db, 'configured-key', limit=2)
            self.assertEqual(result['recovered'], 1)
            self.assertEqual(legacy_available.tmdb_data['origin_country'], ['US'])
            self.assertNotIn('country_backfill_attempted_at', legacy_unavailable.tmdb_data or {})
        fetch.assert_awaited_once()
        adapter.detail.assert_awaited_once()

    async def test_cached_tvdb_movie_country_replays_without_credentials(self):
        from core.country_backfill import backfill_catalogue_countries
        from core.catalogue_providers import CatalogueProviders
        raw = {'id':84, 'name':'Cached film', 'originalCountry':'usa'}
        adapter = CatalogueProviders()
        adapter.tmdb_key = adapter.tvdb_key = None
        adapter.detail = AsyncMock()
        async with self.Session() as db:
            work = await catalogue.ingest_document(db, normalize_tvdb(raw, 'movie'), 'tvdb')
            work.attributes = {}
            db.add(MetadataSnapshot(entity_id=work.id, provider='tvdb', kind='movie', external_id='84', payload=raw))
            await db.commit()
            result = await backfill_catalogue_countries(db, adapter)
            await db.refresh(work)
            self.assertEqual(work.attributes['countries'], ['US'])
            self.assertEqual(result['recovered'], 1)
        adapter.detail.assert_not_awaited()

    async def test_catalogue_without_credentials_does_not_consume_retry_window(self):
        from core.country_backfill import backfill_catalogue_countries
        from core.catalogue_providers import CatalogueProviders
        adapter = CatalogueProviders()
        adapter.tmdb_key = adapter.tvdb_key = None
        adapter.detail = AsyncMock(return_value=(normalize_tmdb({'id':42, 'title':'Film', 'origin_country':['US']}, 'movie'), {}))
        async with self.Session() as db:
            work = await catalogue.ingest_document(db, normalize_tmdb({'id':42, 'title':'Film'}, 'movie'), 'tmdb')
            await db.commit()
            await backfill_catalogue_countries(db, adapter)
            self.assertNotIn('country_backfill_attempted_at', work.attributes)
            adapter.detail.assert_not_awaited()
            adapter.tmdb_key = 'configured-key'
            await backfill_catalogue_countries(db, adapter)
            self.assertEqual(work.attributes['countries'], ['US'])
        adapter.detail.assert_awaited_once()

    async def test_country_backfill_game_fetch_book_isbn_and_protected_origin(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from core.country_backfill import backfill_catalogue_countries
        from models.catalogue import CatalogueIdentity

        async with self.Session() as db:
            game_raw = {"id": 1, "name": "Game", "involved_companies": [
                {"id": 1, "developer": True, "company": {"id": 10, "name": "Canadian studio"}},
                {"id": 2, "publisher": True, "company": {"id": 11, "name": "French publisher"}},
            ]}
            game = await catalogue.ingest_document(db, normalize_igdb(game_raw), "igdb")
            book = await catalogue.ingest_document(db, normalize_hardcover({
                "id": 1, "title": "Book", "_editions": [{"id": 1, "isbn_13": "9783551354013"}],
            }), "hardcover")
            movie = await catalogue.ingest_document(db, normalize_tmdb({"id": 7, "title": "Movie"}, "movie"), "tmdb")
            movie.attributes = {"origin_countries": ["GB"]}
            movie.protected_fields = ["attributes.origin_countries"]
            db.add(MetadataSnapshot(provider="tmdb", kind="movie", external_id="7", entity_id=movie.id,
                                    payload={"id": 7, "title": "Movie", "origin_country": ["US"]}))
            await db.commit()
            game_raw["involved_companies"][0]["company"]["country"] = 124
            game_raw["involved_companies"][1]["company"]["country"] = 250
            providers = SimpleNamespace(http=None, validate=lambda *_: None, igdb=AsyncMock(return_value=[game_raw]),
                                        openlibrary_isbn=AsyncMock(return_value="OL1M"),
                                        detail=AsyncMock())
            with patch("core.openlibrary.get", AsyncMock(return_value={
                "key": "/books/OL1M", "isbn_13": ["9783551354013"], "publish_country": "gw",
            })):
                result = await backfill_catalogue_countries(db, providers)
            self.assertEqual(result["failed"], 0)
            self.assertEqual(game.attributes["countries"], ["CA"])
            self.assertEqual(game.attributes["publisher_countries"], ["FR"])
            self.assertEqual(book.attributes["countries"], ["DE"])
            self.assertEqual(movie.attributes["countries"], ["GB"])
            self.assertEqual(movie.attributes["origin_countries"], ["GB"])
            providers.openlibrary_isbn.assert_awaited_once_with("9783551354013")
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueIdentity).where(
                CatalogueIdentity.namespace == "openlibrary.book")), 0)
            self.assertEqual((await backfill_catalogue_countries(db, providers))["examined"], 0)

    async def test_country_rollup_retains_countries_from_all_ingested_edition_pages(self):
        from core.openlibrary import normalize
        async with self.Session() as db:
            for id, country in ((1, "nyu"), (2, "gw")):
                doc = normalize({"key": "/works/OL1W", "title": "Book", "_editions": [
                    {"key": f"/books/OL{id}M", "works": [{"key": "/works/OL1W"}], "publish_country": country},
                ]})
                work = await catalogue.ingest_document(db, doc, "openlibrary")
            self.assertEqual(work.attributes["countries"], ["DE", "US"])
            editions = list(await db.scalars(select(CatalogueEntity).where(CatalogueEntity.kind == "edition")))
            self.assertEqual([e.attributes["countries"] for e in editions], [["US"], ["DE"]])

    async def test_legacy_country_sweep_selects_missing_rows_and_retries_weekly(self):
        from unittest.mock import patch
        from core import country_backfill
        async with self.Session() as db:
            missing = Media(media_type=MediaType.movie, title="Missing", tmdb_id=1, tmdb_data={"runtime": 80})
            known = Media(media_type=MediaType.movie, title="Known", tmdb_id=2, tmdb_data={"origin_country": ["GB"]})
            unresolved = Media(media_type=MediaType.movie, title="Unresolved", tmdb_id=3)
            show = Show(title="Series", tmdb_id=10, tmdb_data={})
            db.add_all([missing, known, unresolved, show])
            await db.commit()
            with patch.object(country_backfill.tmdb, "get_movie", AsyncMock(side_effect=[
                {"id": 1, "origin_country": ["US"]}, {"id": 3},
            ])) as movies, patch.object(country_backfill.tmdb, "get_show", AsyncMock(return_value={"id": 10, "origin_country": ["JP"]})) as shows:
                result = await country_backfill.backfill_legacy_countries(db, "key")
                self.assertEqual((result["examined"], result["recovered"]), (3, 2))
                self.assertEqual(missing.tmdb_data["runtime"], 80)
                self.assertEqual(known.tmdb_data["origin_country"], ["GB"])
                self.assertEqual(show.tmdb_data["origin_country"], ["JP"])
                self.assertEqual((await country_backfill.backfill_legacy_countries(db, "key"))["examined"], 0)
                self.assertEqual(movies.await_count, 2)
                shows.assert_awaited_once()

    async def test_book_providers_share_verified_isbn_work_and_edition_in_both_orders(
        self,
    ):
        from core.openlibrary import normalize
        from test_openlibrary import sample
        from core.catalogue_normalize import normalize_hardcover

        for order in [("hardcover", "openlibrary"), ("openlibrary", "hardcover")]:
            async with self.Session() as db:
                documents = {
                    "hardcover": normalize_hardcover(fixture("hardcover")),
                    "openlibrary": normalize(sample()),
                }
                first = await catalogue.ingest_document(
                    db, documents[order[0]], order[0]
                )
                second = await catalogue.ingest_document(
                    db, documents[order[1]], order[1]
                )
                self.assertEqual(first.id, second.id)
                isbn = await catalogue.resolve_identity(db, "isbn.13", "9783551354013")
                native = await catalogue.resolve_identity(
                    db, "openlibrary.edition", "OL1M"
                )
                self.assertEqual(isbn.entity_id, native.entity_id)
                self.assertEqual(
                    (await db.get(BookEdition, isbn.entity_id)).work_id, first.id
                )
                self.assertEqual(first.name, fixture("hardcover")["title"])
                self.assertEqual(
                    (await db.get(BookEdition, isbn.entity_id)).language, "de"
                )
                self.assertTrue(
                    await db.scalar(
                        select(func.count()).select_from(CharacterAppearance)
                    )
                )
                await db.rollback()

    async def test_book_native_work_and_isbn_conflict_do_not_silently_merge(self):
        from core.openlibrary import normalize
        from test_openlibrary import sample

        async with self.Session() as db:
            await catalogue.ingest_document(
                db, normalize_hardcover(fixture("hardcover")), "hardcover"
            )
            other = sample()
            other["_editions"] = []
            await catalogue.ingest_document(db, normalize(other), "openlibrary")
            await db.commit()
            with self.assertRaises(catalogue.IdentityConflict):
                async with db.begin_nested():
                    await catalogue.ingest_document(
                        db, normalize(sample()), "openlibrary"
                    )
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(CatalogueEntity)
                    .where(CatalogueEntity.kind == "book")
                ),
                2,
            )

    async def test_hardcover_durable_daily_budget_counts_failed_requests_and_resets(
        self,
    ):
        import httpx
        from unittest.mock import patch
        from core.catalogue_providers import ProviderHTTP
        from core.config import settings
        from models.catalogue import MetadataProviderBudget

        async def handle(request):
            return httpx.Response(400)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            http = ProviderHTTP(client, self.Session)
            with patch.object(settings, "hardcover_daily_budget", 1):
                with self.assertRaisesRegex(ProviderError, "bad_response"):
                    await http.request(
                        "hardcover",
                        "GET",
                        "https://api.hardcover.app/test",
                        cache=False,
                    )
                with self.assertRaisesRegex(ProviderError, "daily_budget"):
                    await http.request(
                        "hardcover",
                        "GET",
                        "https://api.hardcover.app/test",
                        cache=False,
                    )
                async with self.Session() as db:
                    row = await db.get(MetadataProviderBudget, "hardcover")
                    self.assertEqual(row.daily_request_count, 1)
                    row.day = "1900-01-01"
                    await db.commit()
                with self.assertRaisesRegex(ProviderError, "bad_response"):
                    await http.request(
                        "hardcover",
                        "GET",
                        "https://api.hardcover.app/test",
                        cache=False,
                    )

    async def test_repeated_imports_namespace_collisions_and_partial_fallback(self):
        async with self.Session() as db:
            primary = await catalogue.ingest_document(
                db, normalize_igdb(fixture("igdb")), "igdb"
            )
            id = primary.id
            name = primary.name
            await db.commit()
            again = await catalogue.ingest_document(
                db, normalize_igdb(fixture("igdb")), "igdb"
            )
            fallback = await catalogue.ingest_document(
                db, normalize_rawg(fixture("rawg")), "rawg"
            )
            self.assertEqual((again.id, fallback.id), (id, id))
            self.assertEqual(fallback.name, name)
            empty = normalize_igdb({"id": 1942, "name": name, "summary": None})
            await catalogue.ingest_document(db, empty, "igdb")
            self.assertEqual(primary.description, "Sample game synopsis.")
            await db.commit()
            credits = (
                (
                    await db.execute(
                        select(CatalogueCredit).where(CatalogueCredit.work_id == id)
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(
                len(credits), len({(c.provider, c.source_key) for c in credits})
            )
            org1 = await catalogue.upsert_entity(
                db,
                entity("organization", "tmdb.company", {"id": 7, "name": "Same name"}),
                "tmdb",
            )
            org2 = await catalogue.upsert_entity(
                db,
                entity("organization", "tmdb.network", {"id": 7, "name": "Same name"}),
                "tmdb",
            )
            self.assertNotEqual(org1.id, org2.id)
            # The DB enforces kind boundaries even outside repository helpers.
            async with db.begin_nested() as savepoint:
                with self.assertRaises(IntegrityError):
                    await db.execute(
                        text(
                            "INSERT INTO catalogue_identities(entity_id,namespace,external_id,source) VALUES (:id,'hardcover.author','777','test')"
                        ),
                        {"id": org1.id},
                    )
                await savepoint.rollback()

    async def test_tmdb_cross_kind_imdb_claim_keeps_native_work_separate(self):
        from core.catalogue_additive import fill_document
        async with self.Session.begin() as db:
            series = await catalogue.ingest_document(db, normalize_tmdb(
                dict(id=42, name='Series', imdb_id='tt1234567'), 'series'), 'tmdb')
            doc = normalize_tmdb(dict(id=42, title='Movie', imdb_id='tt1234567'), 'movie')
            original = deepcopy(doc)
            movie = await catalogue.ingest_document(db, doc, 'tmdb')
            self.assertNotEqual(series.id, movie.id)
            self.assertEqual((await fill_document(db, doc, 'tmdb')).id, movie.id)
            self.assertEqual(doc['work'], original['work'])
            for ns, key, owner in [('imdb.title', 'tt1234567', series), ('tmdb.movie', '42', movie),
                                   ('tmdb.series', '42', series)]:
                self.assertEqual((await catalogue.resolve_identity(db, ns, key)).entity_id, owner.id)
            other = normalize_tmdb(dict(id=43, title='Other', imdb_id='tt1234568'), 'movie')
            await catalogue.ingest_document(db, other, 'tmdb')
            with self.assertRaises(catalogue.IdentityConflict):
                await catalogue.ingest_document(db, normalize_tmdb(
                    dict(id=42, title='Movie', imdb_id='tt1234568'), 'movie'), 'tmdb')

    async def test_conflicting_mapping_rolls_back_and_manual_fields_survive(self):
        async with self.Session() as db:
            work = await catalogue.ingest_document(
                db, normalize_igdb(fixture("igdb")), "igdb"
            )
            work.name = "Corrected"
            work.protected_fields = ["name"]
            other = await catalogue.ingest_document(
                db, normalize_rawg({"id": 3328, "name": "Another work"}), "rawg"
            )
            await db.commit()
            async with db.begin_nested():
                with self.assertRaises(catalogue.IdentityConflict):
                    await catalogue.ingest_document(
                        db, normalize_rawg(fixture("rawg")), "rawg"
                    )
            refreshed = await catalogue.ingest_document(
                db, normalize_igdb(fixture("igdb")), "igdb"
            )
            self.assertEqual(refreshed.name, "Corrected")
            self.assertNotEqual(work.id, other.id)
            with self.assertRaises(catalogue.IdentityConflict):
                await catalogue.bind_identity(
                    db, work.id, "rawg.game", "3328", "reviewed"
                )
            with self.assertRaises(catalogue.IdentityConflict):
                await catalogue.bind_identity(
                    db, work.id, "isbn.13", "9780747532699", "reviewed"
                )

    async def test_editions_do_not_duplicate_works_and_isbn_collision_stops_import(
        self,
    ):
        async with self.Session() as db:
            doc = normalize_hardcover(fixture("hardcover"))
            work = await catalogue.ingest_document(db, doc, "hardcover")
            await catalogue.ingest_document(db, doc, "hardcover")
            count = (
                await db.execute(
                    select(func.count())
                    .select_from(CatalogueEntity)
                    .where(CatalogueEntity.kind == "book")
                )
            ).scalar_one()
            self.assertEqual(count, 1)
            editions = (
                (
                    await db.execute(
                        select(BookEdition).where(BookEdition.work_id == work.id)
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(editions), len(doc["editions"]))
            edition_id = editions[0].entity_id
            await catalogue.bind_identity(
                db, edition_id, "isbn.13", "9780747532699", "reviewed"
            )
            other = entity(
                "edition", "hardcover.edition", {"id": 9999999, "name": "Other"}
            )
            other["identities"].append(
                {"namespace": "isbn.13", "external_id": "9780747532699"}
            )
            linked = await catalogue.upsert_entity(db, other, "hardcover")
            # A trusted edition ISBN links to that edition; it never maps a work.
            self.assertEqual(linked.id, edition_id)

    async def test_refresh_cache_failure_last_good_and_single_worker_claim(self):
        adapter = AsyncMock()
        adapter.validate = lambda *a: None

        async def details(*args):
            await asyncio.sleep(0.1)
            return normalize_igdb(fixture("igdb")), {"public": "payload"}

        adapter.detail.side_effect = details

        async def refresh():
            async with self.Session() as db:
                return await catalogue.refresh_metadata(
                    db, adapter, "igdb", "game", "1942"
                )

        results = await asyncio.gather(refresh(), refresh())
        self.assertEqual(adapter.detail.await_count, 1)
        self.assertIn("updated", [r["status"] for r in results])
        self.assertEqual((await refresh())["status"], "cached")
        async with self.Session() as db:
            state = (await db.execute(select(MetadataSnapshot))).scalar_one()
            state.expires_at = datetime.utcnow() - timedelta(seconds=1)
            await db.commit()
        adapter.detail.side_effect = ProviderError("unavailable")
        result = await refresh()
        self.assertEqual(result["status"], "last_good")
        async with self.Session() as db:
            state = (await db.execute(select(MetadataSnapshot))).scalar_one()
            self.assertEqual(state.payload, {"public": "payload"})
            self.assertIsNone(state.lease_token)
            self.assertIsNotNone(state.next_attempt_at)
        self.assertEqual((await refresh())["status"], "last_good")

    async def test_catalogue_write_lock_reacquires_after_a_savepoint_rollback(self):
        test_lock = text("SELECT pg_try_advisory_xact_lock(735903601)")
        async with self.Session() as writer, self.Session() as probe:
            savepoint = await writer.begin_nested()
            await catalogue.write_lock(writer)
            self.assertFalse(await probe.scalar(test_lock))
            await probe.rollback()
            await savepoint.rollback()
            self.assertTrue(await probe.scalar(test_lock))
            await probe.rollback()

            await catalogue.write_lock(writer)
            async with writer.begin_nested():
                await catalogue.write_lock(writer)
            self.assertFalse(await probe.scalar(test_lock))
            await probe.rollback()
            await writer.commit()
            self.assertTrue(await probe.scalar(test_lock))

    async def test_snapshot_claim_and_cancellation_do_not_wait_for_unrelated_catalogue_write(self):
        started = asyncio.Event()
        provider_wait = asyncio.Event()
        adapter = AsyncMock()
        adapter.validate = lambda *args: None

        async def detail(*args, **kwargs):
            started.set()
            await provider_wait.wait()
            return normalize_igdb(fixture('igdb')), {'public': 'payload'}

        adapter.detail.side_effect = detail

        async def refresh():
            async with self.Session() as db:
                return await catalogue.refresh_metadata(db, adapter, 'igdb', 'game', '1942')

        async with self.Session() as writer, self.Session() as reader:
            reader.add(MetadataSnapshot(provider='igdb', kind='game', external_id='1942'))
            await reader.commit()
            stale = await reader.scalar(select(MetadataSnapshot))
            self.assertIsNone(stale.lease_token)
            await catalogue.write_lock(writer)
            first = asyncio.create_task(refresh())
            try:
                await asyncio.wait_for(started.wait(), 3)
                second = await asyncio.wait_for(catalogue.refresh_metadata(
                    reader, adapter, 'igdb', 'game', '1942'), 3)
                self.assertEqual(second['status'], 'refreshing')
                self.assertEqual(adapter.detail.await_count, 1)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(first, 3)
                async with self.Session() as db:
                    row = await db.scalar(select(MetadataSnapshot))
                    self.assertIsNone(row.lease_token)
                    self.assertIsNone(row.lease_until)
            finally:
                await writer.rollback()
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        provider_wait.set()
        self.assertEqual((await refresh())['status'], 'updated')

    async def test_performance_cross_work_foreign_keys_and_restrict_deletion(self):
        async with self.Session() as db:
            doc = normalize_tvdb(fixture("tvdb"))
            first = await catalogue.ingest_document(db, doc, "tvdb")
            other = await catalogue.ingest_document(
                db, normalize_igdb(fixture("igdb")), "igdb"
            )
            credit = (
                (
                    await db.execute(
                        select(CatalogueCredit).where(
                            CatalogueCredit.work_id == first.id
                        )
                    )
                )
                .scalars()
                .first()
            )
            character = await catalogue.upsert_entity(
                db,
                entity("character", "igdb.character", {"id": 444, "name": "Character"}),
                "igdb",
            )
            appearance = await catalogue.upsert(
                db,
                CharacterAppearance,
                {
                    "work_id": first.id,
                    "character_id": character.id,
                    "provider": "reviewed",
                },
                ["work_id", "character_id", "provider"],
            )
            performance = await catalogue.link_performance(
                db, credit.id, appearance.id, "en"
            )
            self.assertEqual(performance.work_id, first.id)
            foreign = await catalogue.upsert(
                db,
                CharacterAppearance,
                {"work_id": other.id, "character_id": character.id, "provider": "igdb"},
                ["work_id", "character_id", "provider"],
            )
            with self.assertRaises(catalogue.IdentityConflict):
                await catalogue.link_performance(db, credit.id, foreign.id)
            async with db.begin_nested() as savepoint:
                with self.assertRaises(IntegrityError):
                    await db.execute(
                        text("DELETE FROM catalogue_entities WHERE id=:id"),
                        {"id": first.id},
                    )
                await savepoint.rollback()

    async def test_prices_verified_identity_cache_no_offer_and_last_good_low(self):
        async with self.Session() as db:
            work = await catalogue.ingest_document(
                db, normalize_igdb(fixture("igdb")), "igdb"
            )
            await db.commit()
            client = AsyncMock()
            client.steam_prices.return_value = {
                "itad_id": "018d937f-1212-7232-b23f-a046f6fd4a57",
                "current": {"amountInt": 4999, "currency": "EUR"},
                "historical_low": {"amountInt": 299, "currency": "EUR"},
                "historical_low_at": "2024-06-27",
                "url": "https://itad.link/example",
                "payload": {},
            }
            with self.assertRaises(catalogue.IdentityConflict):
                await catalogue.refresh_prices(db, client, work.id, "111", "DE")
            result = await catalogue.refresh_prices(db, client, work.id, "292030", "DE")
            self.assertEqual(result["status"], "updated")
            self.assertEqual(
                (await catalogue.refresh_prices(db, client, work.id, "292030", "DE"))[
                    "status"
                ],
                "cached",
            )
            state = (
                await db.execute(
                    select(MetadataSnapshot).where(MetadataSnapshot.provider == "itad")
                )
            ).scalar_one()
            state.expires_at = datetime.utcnow() - timedelta(seconds=1)
            await db.commit()
            client.steam_prices.return_value = {
                **client.steam_prices.return_value,
                "current": None,
                "historical_low": None,
                "historical_low_at": None,
                "url": None,
            }
            await catalogue.refresh_prices(db, client, work.id, "292030", "DE")
            row = (await db.execute(select(SteamPriceSnapshot))).scalar_one()
            await db.refresh(row)
            self.assertIsNone(row.current)
            self.assertEqual(row.historical_low["amountInt"], 299)
            state.expires_at = datetime.utcnow() - timedelta(seconds=1)
            await db.commit()
            client.steam_prices.return_value["historical_low"] = {
                "amountInt": 199,
                "currency": "EUR",
            }
            await catalogue.refresh_prices(db, client, work.id, "292030", "DE")
            await db.refresh(row)
            self.assertEqual(row.historical_low["amountInt"], 299)
            self.assertEqual(row.historical_low_at, "2024-06-27")
            state.expires_at = datetime.utcnow() - timedelta(seconds=1)
            await db.commit()
            client.steam_prices.side_effect = RuntimeError("private provider error")
            result = await catalogue.refresh_prices(db, client, work.id, "292030", "DE")
            self.assertEqual(result["status"], "last_good")
            self.assertEqual(result["error_code"], "ingestion_failed")
            self.assertEqual(
                (await catalogue.refresh_prices(db, client, work.id, "292030", "DE"))[
                    "status"
                ],
                "last_good",
            )
            state.lease_token = "other-worker"
            state.lease_until = datetime.utcnow() + timedelta(minutes=1)
            await db.commit()
            self.assertEqual(
                (await catalogue.refresh_prices(db, client, work.id, "292030", "DE"))[
                    "status"
                ],
                "refreshing",
            )

    async def test_placeholder_names_and_unexpected_failures_retain_last_good(self):
        async with self.Session() as db:
            doc = normalize_igdb(fixture("igdb"))
            work = await catalogue.ingest_document(db, doc, "igdb")
            name = work.name
            partial = normalize_igdb(
                {"id": 99999, "name": "Other", "similar_games": [{"id": 1942}]}
            )
            await catalogue.ingest_document(db, partial, "igdb")
            self.assertEqual(work.name, name)
            stub = await catalogue.upsert_entity(
                db, entity("person", "tmdb.person", {"id": 777}), "legacy"
            )
            self.assertNotIn("name", stub.field_sources)
            await catalogue.upsert_entity(
                db,
                entity("person", "tmdb.person", {"id": 777, "name": "Known"}),
                "tmdb",
            )
            self.assertEqual(stub.name, "Known")
            await db.commit()
            adapter = AsyncMock()
            adapter.validate = lambda *args: None
            adapter.detail.return_value = (doc, {"known": "payload"})
            await catalogue.refresh_metadata(db, adapter, "igdb", "game", "1942")
            state = (await db.execute(select(MetadataSnapshot))).scalar_one()
            state.expires_at = datetime.utcnow() - timedelta(seconds=1)
            await db.commit()
            adapter.detail.side_effect = RuntimeError("private provider error")
            result = await catalogue.refresh_metadata(
                db, adapter, "igdb", "game", "1942"
            )
            self.assertEqual(result["status"], "last_good")
            self.assertEqual(result["error_code"], "ingestion_failed")
            self.assertNotIn("private", str(result))
            await db.refresh(state, attribute_names=["payload", "lease_token", "next_attempt_at"])
            self.assertEqual(state.payload, {"known": "payload"})
            self.assertIsNone(state.lease_token)
            self.assertIsNotNone(state.next_attempt_at)
            # An unexpected failure after canonical writes must roll them back.
            state.next_attempt_at = None
            await db.commit()
            broken = deepcopy(doc)
            broken["work"]["name"] = "Faulty overwrite"
            broken["credits"][0].pop("source_key")
            adapter.detail.side_effect = None
            adapter.detail.return_value = (broken, {"faulty": "payload"})
            result = await catalogue.refresh_metadata(
                db, adapter, "igdb", "game", "1942"
            )
            self.assertEqual(result["status"], "last_good")
            self.assertEqual(result["error_code"], "ingestion_failed")
            await db.refresh(work)
            await db.refresh(state, attribute_names=["payload"])
            self.assertEqual(work.name, name)
            self.assertEqual(state.payload, {"known": "payload"})

    async def test_partial_relations_preserve_known_labels_and_attributes(self):
        async with self.Session() as db:
            raw = {
                "id": 550,
                "title": "Film",
                "credits": {
                    "cast": [
                        {
                            "id": 7,
                            "name": "Actor",
                            "credit_id": "stable-credit",
                            "character": "Hero",
                            "order": 0,
                        }
                    ]
                },
            }
            film = await catalogue.ingest_document(
                db, normalize_tmdb(raw, "movie"), "tmdb"
            )
            raw["credits"]["cast"][0].pop("character")
            raw["credits"]["cast"][0].pop("order")
            await catalogue.ingest_document(db, normalize_tmdb(raw, "movie"), "tmdb")
            credit = (
                await db.execute(
                    select(CatalogueCredit).where(CatalogueCredit.work_id == film.id)
                )
            ).scalar_one()
            self.assertEqual(credit.character_label, "Hero")
            self.assertEqual(credit.position, 0)
            book = {
                "id": 1,
                "title": "Book",
                "_characters": [
                    {
                        "id": 2,
                        "character": {"id": 3, "name": "Character"},
                        "spoiler": True,
                        "only_mentioned": False,
                    }
                ],
                "_series": [
                    {
                        "id": 4,
                        "series": {"id": 5, "name": "Series"},
                        "position": 1,
                        "compilation": False,
                    }
                ],
            }
            work = await catalogue.ingest_document(
                db, normalize_hardcover(book), "hardcover"
            )
            for key in ("spoiler", "only_mentioned"):
                book["_characters"][0].pop(key)
            for key in ("position", "compilation"):
                book["_series"][0].pop(key)
            await catalogue.ingest_document(db, normalize_hardcover(book), "hardcover")
            appearance = (
                await db.execute(
                    select(CharacterAppearance).where(
                        CharacterAppearance.work_id == work.id
                    )
                )
            ).scalar_one()
            relation = (
                await db.execute(
                    select(CatalogueRelationship).where(
                        CatalogueRelationship.source_id == work.id
                    )
                )
            ).scalar_one()
            self.assertEqual(
                appearance.attributes, {"spoiler": True, "only_mentioned": False}
            )
            self.assertEqual(relation.attributes, {"position": 1, "compilation": False})

    async def test_steam_price_identity_cannot_be_removed_or_reassigned(self):
        async with self.Session() as db:
            work = await catalogue.ingest_document(
                db, normalize_igdb(fixture("igdb")), "igdb"
            )
            other = await catalogue.upsert_entity(
                db, entity("game", "igdb.game", {"id": 99999, "name": "Other"}), "igdb"
            )
            db.add(
                SteamPriceSnapshot(
                    work_id=work.id, steam_app_id="292030", country="DE", payload={}
                )
            )
            await db.commit()
            for sql in (
                "DELETE FROM catalogue_identities WHERE namespace='steam.app' AND external_id='292030'",
                "UPDATE catalogue_identities SET entity_id=:other WHERE namespace='steam.app' AND external_id='292030'",
            ):
                async with db.begin_nested() as savepoint:
                    with self.assertRaises(IntegrityError):
                        await db.execute(text(sql), {"other": other.id})
                    await savepoint.rollback()

    async def test_linked_performer_credit_cannot_become_nonperformer(self):
        async with self.Session() as db:
            work = await catalogue.ingest_document(
                db, normalize_tvdb(fixture("tvdb")), "tvdb"
            )
            credit = (
                (
                    await db.execute(
                        select(CatalogueCredit).where(
                            CatalogueCredit.work_id == work.id,
                            CatalogueCredit.role == "actor",
                        )
                    )
                )
                .scalars()
                .first()
            )
            character = await catalogue.upsert_entity(
                db,
                entity("character", "igdb.character", {"id": 999, "name": "Character"}),
                "igdb",
            )
            appearance = await catalogue.upsert(
                db,
                CharacterAppearance,
                {
                    "work_id": work.id,
                    "character_id": character.id,
                    "provider": "reviewed",
                },
                ["work_id", "character_id", "provider"],
            )
            performance = await catalogue.link_performance(db, credit.id, appearance.id)
            await db.commit()
            async with db.begin_nested() as savepoint:
                with self.assertRaises(IntegrityError):
                    await db.execute(
                        text("UPDATE catalogue_credits SET role='writer' WHERE id=:id"),
                        {"id": credit.id},
                    )
                await savepoint.rollback()
            self.assertTrue(await catalogue.unlink_performance(db, performance.id))
            await db.flush()
            self.assertFalse(await catalogue.unlink_performance(db, performance.id))
            await db.execute(
                text("UPDATE catalogue_credits SET role='writer' WHERE id=:id"),
                {"id": credit.id},
            )
            await db.refresh(credit)
            self.assertEqual(credit.role, "writer")
            with self.assertRaises(catalogue.IdentityConflict):
                await catalogue.link_performance(db, credit.id, appearance.id)

    async def test_edition_with_credits_cannot_move_to_another_work(self):
        async with self.Session() as db:
            doc = normalize_hardcover(fixture("hardcover"))
            doc["credits"].append(
                {
                    "contributor": entity(
                        "person", "hardcover.author", {"id": 999, "name": "Translator"}
                    ),
                    "role": "translator",
                    "source_key": "edition-translator",
                    "edition_identity": doc["editions"][0]["entity"]["identities"][0],
                }
            )
            work = await catalogue.ingest_document(db, doc, "hardcover")
            other = await catalogue.upsert_entity(
                db,
                entity("book", "hardcover.book", {"id": 99999, "name": "Other"}),
                "hardcover",
            )
            edition = (
                (
                    await db.execute(
                        select(BookEdition).where(BookEdition.work_id == work.id)
                    )
                )
                .scalars()
                .first()
            )
            await db.commit()
            async with db.begin_nested() as savepoint:
                with self.assertRaises(IntegrityError):
                    await db.execute(
                        text(
                            "UPDATE catalogue_book_editions SET work_id=:other WHERE entity_id=:id"
                        ),
                        {"id": edition.entity_id, "other": other.id},
                    )
                await savepoint.rollback()

    async def test_concurrent_performer_insert_and_role_change_are_serialized(self):
        async with self.Session() as db:
            work = await catalogue.ingest_document(
                db, normalize_tvdb(fixture("tvdb")), "tvdb"
            )
            credit = (
                (
                    await db.execute(
                        select(CatalogueCredit).where(
                            CatalogueCredit.work_id == work.id,
                            CatalogueCredit.role == "actor",
                        )
                    )
                )
                .scalars()
                .first()
            )
            char = await catalogue.upsert_entity(
                db,
                entity("character", "igdb.character", {"id": 999, "name": "Character"}),
                "igdb",
            )
            appearance = await catalogue.upsert(
                db,
                CharacterAppearance,
                {"work_id": work.id, "character_id": char.id, "provider": "reviewed"},
                ["work_id", "character_id", "provider"],
            )
            ids = {
                "work_id": work.id,
                "credit_id": credit.id,
                "appearance_id": appearance.id,
            }
            await db.commit()
        for performance_first in (False, True):
            ready, release = asyncio.Event(), asyncio.Event()

            async def first():
                async with self.Session() as db:
                    if performance_first:
                        db.add(CharacterPerformance(**ids, language="en"))
                        await db.flush()
                    else:
                        await db.execute(
                            text(
                                "UPDATE catalogue_credits SET role='writer' WHERE id=:id"
                            ),
                            {"id": ids["credit_id"]},
                        )
                    ready.set()
                    await release.wait()
                    await db.commit()

            async def second():
                async with self.Session() as db:
                    with self.assertRaises(IntegrityError):
                        if performance_first:
                            await db.execute(
                                text(
                                    "UPDATE catalogue_credits SET role='writer' WHERE id=:id"
                                ),
                                {"id": ids["credit_id"]},
                            )
                        else:
                            db.add(CharacterPerformance(**ids, language="en"))
                            await db.flush()
                        await db.commit()
                    await db.rollback()

            task1 = asyncio.create_task(first())
            try:
                await asyncio.wait_for(ready.wait(), 3)
                task2 = asyncio.create_task(second())
                await asyncio.sleep(0.1)
                self.assertFalse(task2.done())
            finally:
                release.set()
            await asyncio.wait_for(asyncio.gather(task1, task2), 5)
            async with self.Session() as db:
                await db.execute(
                    text(
                        "DELETE FROM catalogue_character_performances WHERE credit_id=:id"
                    ),
                    {"id": ids["credit_id"]},
                )
                await db.execute(
                    text("UPDATE catalogue_credits SET role='actor' WHERE id=:id"),
                    {"id": ids["credit_id"]},
                )
                await db.commit()

    async def test_legacy_backfill_preserves_media_ids_and_person_links(self):
        from models.users import User
        from models.events import WatchEvent
        from models.lists import List, ListItem
        from models.tracking import TrackedEntry

        async with self.Session() as db:
            db.add(
                User(
                    id=1,
                    email="test@example.com",
                    username="test",
                    api_key="disposable-key",
                )
            )
            await db.flush()
            movie = Media(id=40, tmdb_id=550, media_type=MediaType.movie, title="Movie")
            person = Media(
                id=41,
                tmdb_id=7,
                media_type=MediaType.person,
                title="Person",
                poster_path="https://image.tmdb.org/t/p/w185/portrait.jpg",
            )
            show = Show(id=42, tvdb_id=121361, title="Show", canonical_source="tvdb")
            db.add_all([movie, person, show])
            await db.commit()
            db.add(List(id=1, user_id=1, name="People"))
            await db.flush()
            db.add_all(
                [
                    ListItem(id=1, list_id=1, media_id=41),
                    WatchEvent(
                        id=1,
                        user_id=1,
                        media_id=40,
                        completed=True,
                        play_count=2,
                        watched_at=datetime(2020, 1, 1),
                    ),
                    TrackedEntry(
                        id=1,
                        user_id=1,
                        media_id=40,
                        status="completed",
                        manual_score=8.5,
                        progress=12,
                    ),
                ]
            )
            await db.commit()
            result = await catalogue.backfill_legacy(db, limit=1)
            self.assertEqual(result["media_cursor"], 40)
            self.assertTrue(result["has_more"])
            result = await catalogue.backfill_legacy(
                db, result["media_cursor"], result["show_cursor"], 1
            )
            self.assertEqual(result["media_cursor"], 41)
            await catalogue.backfill_legacy(db)
            links = (
                (
                    await db.execute(
                        select(CatalogueLegacyLink).order_by(
                            CatalogueLegacyLink.media_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual([r.media_id for r in links], [40, 41])
            canonical_person = await db.get(CatalogueEntity, links[1].entity_id)
            self.assertEqual(canonical_person.image_url, person.poster_path)
            self.assertEqual((await db.get(Show, 42)).canonical_source, "tvdb")
            self.assertEqual((await db.get(Media, 41)).media_type, MediaType.person)
            self.assertEqual((await db.get(ListItem, 1)).media_id, 41)
            self.assertEqual((await db.get(WatchEvent, 1)).play_count, 2)
            self.assertEqual(
                (await db.get(WatchEvent, 1)).watched_at, datetime(2020, 1, 1)
            )
            self.assertEqual((await db.get(TrackedEntry, 1)).manual_score, 8.5)
            self.assertEqual((await db.get(TrackedEntry, 1)).progress, 12)


@unittest.skipUnless(URL, "Requires disposable catalogue PostgreSQL")
class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_additive_upgrade_existing_rows_and_empty_parents(self):
        if ":55449/catalogue_test" not in URL:
            raise RuntimeError("Refusing non-disposable catalogue DB")
        engine = create_async_engine(URL)
        try:
            for populated in (False, True, "invalid"):
                schema = "catalogue_migration_" + uuid.uuid4().hex
                async with engine.connect() as conn:
                    tx = await conn.begin()
                    await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                    await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                    await conn.execute(
                        text("CREATE TABLE media (id integer PRIMARY KEY, title text)")
                    )
                    await conn.execute(
                        text(
                            "CREATE TABLE shows (id integer PRIMARY KEY, canonical_source text)"
                        )
                    )
                    if populated:
                        await conn.execute(
                            text("INSERT INTO media VALUES (17,'Legacy person')")
                        )
                        await conn.execute(text("INSERT INTO shows VALUES (8,'tvdb')"))

                    def upgrade(sync_conn):
                        with Operations.context(MigrationContext.configure(sync_conn)):
                            importlib.import_module(
                                "migrations.versions.mt036_catalogue_foundation"
                            ).upgrade()

                    await conn.run_sync(upgrade)
                    self.assertEqual(
                        (
                            await conn.execute(
                                text("SELECT count(*) FROM catalogue_entities")
                            )
                        ).scalar_one(),
                        0,
                    )
                    if populated:
                        for sql in (
                            "INSERT INTO catalogue_entities(id,kind,name) VALUES(1,'game','Game'),(2,'book','Book'),(3,'edition','Edition'),(4,'person','Narrator'),(5,'character','Character')",
                            "INSERT INTO catalogue_identities(entity_id,namespace,external_id,source) VALUES(1,'steam.app','123','igdb')",
                            "INSERT INTO catalogue_steam_prices(work_id,steam_app_id,country,payload,historical_low,historical_low_at) VALUES(1,'123','DE','{}',jsonb_build_object('amountInt',299),'2024-06-27')",
                            "INSERT INTO catalogue_book_editions(entity_id,work_id,pages) VALUES(3,2,300)",
                            "INSERT INTO catalogue_credits(id,work_id,contributor_id,edition_id,role,provider,source_key,scope) VALUES(1,2,4,3,'narrator','hardcover','one','edition')",
                            "INSERT INTO catalogue_character_appearances(id,work_id,character_id,provider) VALUES(1,2,5,'hardcover')",
                            "INSERT INTO catalogue_character_performances(work_id,credit_id,appearance_id,language) VALUES(2,1,1,'en')",
                        ):
                            await conn.execute(text(sql))

                    def upgrade_integrity(sync_conn):
                        with Operations.context(MigrationContext.configure(sync_conn)):
                            importlib.import_module(
                                "migrations.versions.mt037_catalogue_reference_integrity"
                            ).upgrade()

                    if populated == "invalid":
                        await conn.execute(
                            text(
                                "DELETE FROM catalogue_identities WHERE namespace='steam.app'"
                            )
                        )
                        async with conn.begin_nested() as savepoint:
                            with self.assertRaises(IntegrityError):
                                await conn.run_sync(upgrade_integrity)
                            await savepoint.rollback()
                        self.assertEqual(
                            (
                                await conn.execute(
                                    text("SELECT count(*) FROM catalogue_steam_prices")
                                )
                            ).scalar_one(),
                            1,
                        )
                        self.assertFalse(
                            (
                                await conn.execute(
                                    text(
                                        "SELECT EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid='catalogue_steam_prices'::regclass AND attname='identity_namespace' AND NOT attisdropped)"
                                    )
                                )
                            ).scalar_one()
                        )
                    else:
                        await conn.run_sync(upgrade_integrity)
                    if populated and populated != "invalid":
                        self.assertEqual(
                            (
                                await conn.execute(
                                    text(
                                        "SELECT identity_namespace,historical_low_at FROM catalogue_steam_prices"
                                    )
                                )
                            ).one(),
                            ("steam.app", "2024-06-27"),
                        )
                    if populated:
                        self.assertEqual(
                            (
                                await conn.execute(
                                    text("SELECT pages FROM catalogue_book_editions")
                                )
                            ).scalar_one(),
                            300,
                        )
                        self.assertEqual(
                            (
                                await conn.execute(
                                    text(
                                        "SELECT count(*) FROM catalogue_character_performances"
                                    )
                                )
                            ).scalar_one(),
                            1,
                        )
                        self.assertEqual(
                            (
                                await conn.execute(text("SELECT id,title FROM media"))
                            ).one(),
                            (17, "Legacy person"),
                        )
                        self.assertEqual(
                            (
                                await conn.execute(
                                    text("SELECT canonical_source FROM shows")
                                )
                            ).scalar_one(),
                            "tvdb",
                        )
                    await tx.rollback()
        finally:
            await engine.dispose()


if __name__ == "__main__":
    unittest.main()
