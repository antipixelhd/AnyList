"""PostgreSQL tests for 3.4 Search after ingestion (Announced games, 3.4.5 screen parity, mt138 indexes)."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, text

import test_games_pg as fixture
from core.catalogue_providers import ProviderHTTP
from core.config import settings
from core.game_browse import GameBrowse, filters
from core.game_browse_sources import GameBrowseSources
from core.screen_local_search import (mirrored_title, project_screen_batch,
                                       project_screen_search_attributes, search_local_screen_catalogue)
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.games import GameEntry


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class SearchAfterIngestion34Tests(unittest.IsolatedAsyncioTestCase):
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def asyncSetUp(self):
        await fixture.GamesDatabaseTests.asyncSetUp(self)

    async def test_342_announced_games_exact_reveal_undated_typo_rename_and_removal(self):
        async with self.Session() as db:
            # 1. Established franchise title with high rating_count
            franchise = CatalogueEntity(
                kind='game',
                name='Starlight Chronicles II',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '1001',
                    'release_date': '2022-11-10',
                    'rating_count': 5000,
                    'hypes': 300,
                },
            )
            # 2. Newly revealed showcase game: undated, 0 engagement, exact match
            reveal_zero = CatalogueEntity(
                kind='game',
                name='Starlight',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '1002',
                    'release_date': None,
                    'rating_count': 0,
                    'hypes': 0,
                },
            )
            # 3. Distinct IGDB ID with same exact name but public reveal evidence (hypes>=2 + Steam)
            reveal_corroborated = CatalogueEntity(
                kind='game',
                name='Starlight',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '1003',
                    'release_date': None,
                    'rating_count': 0,
                    'hypes': 12,
                    'companies': ['Studio Nova'],
                },
            )
            # 4. Renamed game preserving verified former_name and Planning entry
            renamed = CatalogueEntity(
                kind='game',
                name='Aetherbound',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '1004',
                    'release_date': '2026-09-01',
                    'rating_count': 0,
                    'hypes': 5,
                    'former_names': ['Project Skyfall'],
                },
            )
            db.add_all([franchise, reveal_zero, reveal_corroborated, renamed])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=franchise.id, namespace='igdb.game', external_id='1001', source='igdb'),
                CatalogueIdentity(entity_id=reveal_zero.id, namespace='igdb.game', external_id='1002', source='igdb'),
                CatalogueIdentity(entity_id=reveal_corroborated.id, namespace='igdb.game', external_id='1003', source='igdb'),
                CatalogueIdentity(entity_id=reveal_corroborated.id, namespace='steam.app', external_id='991003', source='igdb'),
                CatalogueIdentity(entity_id=renamed.id, namespace='igdb.game', external_id='1004', source='igdb'),
                GameEntry(user_id=self.user.id, work_id=renamed.id, status='planning'),
            ])
            await db.commit()
            renamed_id = renamed.id
            reveal_zero_id = reveal_zero.id

        with patch.object(settings, 'local_igdb_available', True), \
             patch.object(ProviderHTTP, 'request', AsyncMock(side_effect=AssertionError('Zero remote calls'))):
            sources = GameBrowseSources(self.Session)
            browse = GameBrowse(sources)

            # Exact match finds both distinct IGDB IDs (never collapsed), corroborated reveal first,
            # even when high-rating franchise title also matches!
            q_exact = await filters(sources, category='popular', q='Starlight')
            page_exact = await browse.page(q_exact, limit=12)
            ids_exact = [r['igdb_id'] for r in page_exact['rows']]
            self.assertEqual(ids_exact[:2], [1003, 1002])
            self.assertIn(1001, ids_exact)

            # Undated games stay out of date-filtered feeds
            q_dated = await filters(sources, category='popular', q='Starlight', start='2022-01-01', end='2026-12-31')
            page_dated = await browse.page(q_dated, limit=12)
            self.assertEqual([r['igdb_id'] for r in page_dated['rows']], [1001])

            # One bounded broader prefix pass recovers minor typo ("Aetherbounb" -> "Aetherbound")
            q_typo = await filters(sources, category='popular', q='Aetherbounb')
            page_typo = await browse.page(q_typo, limit=12)
            self.assertEqual([r['igdb_id'] for r in page_typo['rows']], [1004])

            # Verified former name remains searchable and Planning list state is intact
            q_former = await filters(sources, category='popular', q='Project Skyfall')
            page_former = await browse.page(q_former, limit=12)
            self.assertEqual([r['igdb_id'] for r in page_former['rows']], [1004])

            async with self.Session() as db:
                entry = await db.scalar(select(GameEntry).where(GameEntry.work_id == renamed_id))
                self.assertEqual(entry.status, 'planning')

                # Live removal replay during search immediately hides removed game
                ent = await db.get(CatalogueEntity, reveal_zero_id)
                ent.attributes = {**(ent.attributes or {}), 'source_active': False}
                await db.commit()

            page_after = await browse.page(q_exact, limit=12)
            self.assertNotIn(1002, [r['igdb_id'] for r in page_after['rows']])
            self.assertIn(1003, [r['igdb_id'] for r in page_after['rows']])

    async def test_local_sales_chart_expiry_recovery_and_bounded_continuation(self):
        from core.catalogue_providers import ProviderError
        from core.game_local_browse import local_attention, build_game_text_branch_queries
        self.assertEqual(len([name for name, _ in build_game_text_branch_queries('It')
                              if name.startswith('trgm_')]), 1)
        now = datetime.now(timezone.utc)
        async with self.Session() as db:
            game = CatalogueEntity(kind='game', name='Ranked', attributes={'game_class':'game', 'igdb_id':'9801'})
            db.add(game)
            await db.flush()
            chart = MetadataSnapshot(provider='igdb', kind='game_browse_ranks', external_id='v1:9:0',
                payload={'source':'Steam Global Top Sellers', 'source_at':int(now.timestamp()) - 4*86400,
                         'offset':0, 'has_more':True, 'rows':[{'game_id':9801}]})
            db.add_all([chart, CatalogueIdentity(entity_id=game.id, namespace='igdb.game',
                                                  external_id='9801', source='igdb')])
            await db.commit()
            with self.assertRaises(ProviderError):
                await local_attention(self.Session, sellers=True)
            chart.payload = dict(chart.payload, source_at=int(now.timestamp()))
            await db.commit()
            data = (await local_attention(self.Session, sellers=True))['data']
            self.assertFalse(data['has_more'])
            self.assertTrue(data['coverage_limited'])
            self.assertEqual([r['igdb_id'] for r in data['rows']], [9801])
            with patch.object(settings, 'local_igdb_available', True):
                sources = GameBrowseSources(self.Session)
                service = GameBrowse(sources)
                query = await filters(sources, category='sellers')
                await service.page(query, limit=6)
                page = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind=='game_browse_pages'))
                page.payload = dict(page.payload, source_at=int(now.timestamp()) - 4*86400)
                await db.commit()
                fresh = await service.page(query, limit=6)
                self.assertEqual(fresh['source_at'], int(now.timestamp()))

    async def test_short_literal_titles_and_ingested_game_aliases(self):
        from core.catalogue import ingest_document
        from core.catalogue_normalize import normalize_igdb, normalize_tmdb
        from core.game_local_browse import local_search

        async with self.Session() as db:
            await ingest_document(db, normalize_tmdb({
                'id': 11999, 'title': 'It', 'original_title': 'Es', 'popularity': 55,
            }, 'movie'), 'tmdb')
            await ingest_document(db, normalize_igdb({
                'id': 92899, 'name': 'Long Name', 'game_type': {'id': 0},
                'alternative_names': [{'name': 'XY'}], 'rating_count': 123,
            }), 'igdb')
            await db.commit()
            for query in ('It', 'es'):
                rows = await search_local_screen_catalogue(db, query, media_type='movie')
                self.assertEqual([row['tmdb_id'] for row in rows], [11999])
            self.assertEqual(await search_local_screen_catalogue(db, 'I%'), [])
            self.assertEqual(await search_local_screen_catalogue(db, 'I__'), [])
        games = await local_search(self.Session, 'xy')
        self.assertEqual([row['external_id'] for row in games], ['92899'])

    async def test_projection_skips_gaps_preserves_edits_and_tracks_new_ingestion(self):
        from core.catalogue import ingest_document
        from core.catalogue_normalize import normalize_tmdb, normalize_tvdb
        async with self.Session() as db:
            empty = CatalogueEntity(kind='movie', name='Missing')
            db.add(empty)
            await db.flush()
            title = CatalogueEntity(kind='series', name='Local', protected_fields=['attributes.original_title'])
            db.add(title)
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=title.id, namespace='tmdb.series', external_id='44', source='tmdb'),
                MetadataSnapshot(provider='tmdb', kind='series', external_id='44', entity_id=title.id,
                                 payload={'id': 44, 'original_name': 'Protected', 'popularity': 24}),
            ])
            await db.commit()
            self.assertEqual(await project_screen_batch(db, after_id=empty.id - 1, limit=1), (empty.id, 0))
            self.assertEqual(await project_screen_batch(db, after_id=empty.id, limit=1), (title.id, 1))
            await db.refresh(title)
            self.assertEqual(title.attributes, {'popularity': 24})
            raw = {'id':44, 'name':'Local', 'original_name':'Protected', 'popularity':32}
            await ingest_document(db, normalize_tmdb(raw, 'series'), 'tmdb')
            self.assertEqual(title.attributes['popularity'], 32)
            self.assertNotIn('original_title', title.attributes)
            tv = {'id':88, 'name':'Local', 'remoteIds':[{'sourceName':'TheMovieDB.com', 'id':'44'}],
                  'aliases':[{'name':'Localized'}, {'name':'Localized'}]}
            await ingest_document(db, normalize_tvdb(tv), 'tvdb')
            self.assertEqual(title.attributes['aliases'], ['Localized'])
            await ingest_document(db, normalize_tvdb(dict(tv, aliases=[])), 'tvdb')
            self.assertEqual(title.attributes['aliases'], [])

    async def test_mirrored_preview_and_first_open_without_a_provider(self):
        from core import settings_store
        from routers.tracking import catalog_preview, import_catalog_title
        from fastapi import Response, HTTPException
        from models import Media

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with patch.object(settings, 'local_screen_search_enabled', True), patch.object(
            settings_store, 'get_user_tmdb_key', AsyncMock(return_value=None)
        ), patch('core.tmdb._get', AsyncMock(side_effect=AssertionError('unexpected network'))) as remote:
            async with self.Session() as db:
                for kind, native in [('movie', 20043), ('series', 20044)]:
                    item = CatalogueEntity(kind=kind, name='Cold')
                    db.add(item)
                    await db.flush()
                    snap = MetadataSnapshot(provider='tmdb', kind=kind, external_id=str(native), entity_id=item.id,
                        fetched_at=now, expires_at=now + timedelta(days=1),
                        payload={'id':native, 'title' if kind == 'movie' else 'name':'Cold', 'genres':[],
                                 'adult':False, 'external_ids':{}, 'seasons':[], 'credits':{'cast':[]}})
                    db.add_all([snap, CatalogueIdentity(entity_id=item.id, namespace='tmdb.'+kind,
                                                        external_id=str(native), source='tmdb')])
                    await db.commit()
                    preview = await catalog_preview(kind, native, Response(), db, self.user)
                    self.assertEqual(preview['title'], 'Cold')
                    result = await import_catalog_title(kind, native, db, self.user)
                    self.assertEqual((await db.get(Media, result['id'])).title, 'Cold')
                    self.assertEqual(await import_catalog_title(kind, native, db, self.user), result)
                    snap.expires_at = now - timedelta(seconds=1)
                    await db.commit()
                    self.assertIsNone(await mirrored_title(db, kind, native))
                    item.attributes = {'source_active': False}
                    await db.commit()
                    with self.assertRaises(HTTPException) as unavailable:
                        await mirrored_title(db, kind, native)
                    self.assertEqual(unavailable.exception.status_code, 404)
                remote.assert_not_awaited()

    async def test_345_screen_projection_original_titles_aliases_and_exclusions(self):
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.Session() as db:
            # 1. Japanese anime movie with original_title and TVDB alias
            spirited = CatalogueEntity(
                kind='movie',
                name='Spirited Away',
                attributes={'genres': [{'id': 16, 'name': 'Animation'}], 'release_date': '2001-07-20'},
            )
            # 2. Low-popularity exact match movie
            indie = CatalogueEntity(
                kind='movie',
                name='Quiet Harbour',
                attributes={'genres': [{'id': 18, 'name': 'Drama'}], 'release_date': '2019-03-01'},
            )
            # 3. Excluded Awards Show series
            oscars = CatalogueEntity(
                kind='series',
                name='The Oscars',
                attributes={'genres': [{'id': 36, 'name': 'Awards Show', 'slug': 'awards-show'}]},
            )
            db.add_all([spirited, indie, oscars])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=spirited.id, namespace='tmdb.movie', external_id='129', source='tmdb'),
                CatalogueIdentity(entity_id=spirited.id, namespace='tvdb.movie', external_id='229', source='tvdb'),
                CatalogueIdentity(entity_id=indie.id, namespace='tmdb.movie', external_id='555129', source='tmdb'),
                CatalogueIdentity(entity_id=oscars.id, namespace='tmdb.series', external_id='27023', source='tmdb'),
                MetadataSnapshot(
                    provider='tmdb',
                    kind='movie',
                    external_id='129',
                    entity_id=spirited.id,
                    payload={'id': 129, 'original_title': 'Sen to Chihiro no Kamikakushi', 'popularity': 85.4, 'vote_count': 16000},
                    coverage={'complete': True},
                    fetched_at=now_naive,
                ),
                MetadataSnapshot(
                    provider='tvdb',
                    kind='movie',
                    external_id='229',
                    entity_id=spirited.id,
                    payload={'id': 229, 'aliases': [{'name': 'Chihiros Reise ins Zauberland', 'language': 'deu'}]},
                    coverage={'complete': True},
                    fetched_at=now_naive,
                ),
                MetadataSnapshot(
                    provider='tmdb',
                    kind='movie',
                    external_id='555129',
                    entity_id=indie.id,
                    payload={'id': 555129, 'original_title': 'Quiet Harbour', 'popularity': 0.4, 'vote_count': 12},
                    coverage={'complete': True},
                    fetched_at=now_naive,
                ),
                MetadataSnapshot(
                    provider='tmdb',
                    kind='series',
                    external_id='27023',
                    entity_id=oscars.id,
                    payload={'id': 27023, 'original_name': 'The Oscars', 'popularity': 42.0, 'vote_count': 400},
                    coverage={'complete': True},
                    fetched_at=now_naive,
                ),
            ])
            await db.commit()

        with patch.object(ProviderHTTP, 'request', AsyncMock(side_effect=AssertionError('Zero remote calls'))):
            async with self.Session() as db:
                updated = await project_screen_search_attributes(db, limit=100)
                await db.commit()
                self.assertEqual(updated, 3)
                self.assertEqual(await project_screen_search_attributes(db, limit=100), 0)

                # Native original_title query matches Spirited Away
                by_orig = await search_local_screen_catalogue(db, 'Sen to Chihiro', media_type='movie')
                self.assertEqual([r['tmdb_id'] for r in by_orig], [129])
                self.assertGreater(by_orig[0]['popularity'], 80.0)

                # TVDB alias query matches Spirited Away
                by_alias = await search_local_screen_catalogue(db, 'Zauberland', media_type='movie')
                self.assertEqual([r['tmdb_id'] for r in by_alias], [129])

                # Low-popularity exact match still found
                by_exact = await search_local_screen_catalogue(db, 'Quiet Harbour', media_type='movie')
                self.assertEqual([r['tmdb_id'] for r in by_exact], [555129])

                # Default exclusions hide Awards Show; Show all (excluded_genres=[]) reveals it
                oscars_default = await search_local_screen_catalogue(db, 'Oscars', media_type='series')
                self.assertEqual(oscars_default, [])
                oscars_all = await search_local_screen_catalogue(db, 'Oscars', media_type='series', excluded_genres=[])
                self.assertEqual([r['tmdb_id'] for r in oscars_all], [27023])


if __name__ == '__main__':
    unittest.main()
