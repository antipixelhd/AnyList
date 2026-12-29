"""Adversarial PostgreSQL regression tests proving all 12 + 7 follow-up review findings are fixed
through real ingestion paths, multi-session concurrency, full browse_page pagination, and compiled SQL EXPLAIN."""
import time
import unittest
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import test_games_pg as fixture
from core import catalogue
from core.browse import browse_page
from core.browse_cursor import (
    ExpiredSearchCursor,
    InvalidSearchCursor,
    decode_search_cursor,
    encode_keyset_cursor,
    screen_search_scope,
)
from core.catalogue_normalize import normalize_igdb, normalize_tmdb
from core.catalogue_providers import ProviderError, ProviderHTTP
from core.config import settings
from core.game_browse import GameBrowse, filters
from core.game_browse_sources import GameBrowseSources
from core.game_local_browse import (
    build_game_text_branch_queries,
    local_attention,
    local_catalogue_feed,
    local_facets,
    local_games,
)
from core.identity_correction import apply_relink
from core.screen_local_search import search_local_screen_catalogue
from models.base import MediaType
from models.catalogue import (
    CatalogueEntity,
    CatalogueIdentity,
    CatalogueLegacyLink,
    MetadataSnapshot,
)
from models.collection import Collection
from models.lists import List, ListItem
from models.media import Media
from models.tracking import ProviderMatch, TrackedEntry, TrackingDeliveryJob


def _has_seq_scan(plan_node, table='catalogue_entities'):
    if not isinstance(plan_node, dict):
        return False
    if plan_node.get('Node Type') == 'Seq Scan' and plan_node.get('Relation Name') == table:
        return True
    return any(_has_seq_scan(child, table) for child in plan_node.get('Plans') or ())


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class ReviewFindingsRegressionTests(unittest.IsolatedAsyncioTestCase):
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def asyncSetUp(self):
        await fixture.GamesDatabaseTests.asyncSetUp(self)

    async def test_finding_1_unrelated_empty_imdb_and_stale_session_cannot_merge(self):
        """(1a) Unrelated movies with distinct providers or empty imdb_id='' MUST NOT merge.
        (1b) A concurrent provider-ID change from another session MUST be seen after locking."""
        async with self.Session() as db:
            matrix = Media(tmdb_id=603, tvdb_id=None, imdb_id='', media_type=MediaType.movie, title='The Matrix')
            toy_story = Media(tmdb_id=None, tvdb_id=999, imdb_id='', media_type=MediaType.movie, title='Toy Story')
            db.add_all([matrix, toy_story])
            await db.commit()
            m_id, t_id = matrix.id, toy_story.id

        async with self.Session() as db:
            res = await apply_relink(db, t_id, m_id, reason='empty_imdb_guess')
            await db.commit()

        self.assertFalse(res['applied'])
        self.assertIn('unverified_identity_equivalence', res['reasons'])
        async with self.Session() as db:
            self.assertIsNotNone(await db.get(Media, m_id))
            self.assertIsNotNone(await db.get(Media, t_id))

        # (1b) Stale session test: Session 1 loads both rows with matching imdb_id;
        # Session 2 changes dup.tmdb_id to a conflicting ID and commits; Session 1 calls apply_relink.
        async with self.Session() as db:
            c = Media(tmdb_id=100, imdb_id='tt0100001', media_type=MediaType.movie, title='Film A')
            d = Media(tmdb_id=None, imdb_id='tt0100001', media_type=MediaType.movie, title='Film A')
            db.add_all([c, d])
            await db.commit()
            c_id, d_id = c.id, d.id

        async with self.Session() as s1:
            # Prime s1's identity map with stale state (d.tmdb_id is None).
            stale_c = await s1.get(Media, c_id)
            stale_d = await s1.get(Media, d_id)
            self.assertIsNone(stale_d.tmdb_id)
            self.assertEqual(stale_c.tmdb_id, 100)

            # Separate session mutates d.tmdb_id to a conflicting value (200) and commits!
            async with self.Session() as s2:
                fresh_d = await s2.get(Media, d_id)
                fresh_d.tmdb_id = 200
                await s2.commit()

            # s1 calls apply_relink: MUST reload fresh locked row and refuse!
            stale_res = await apply_relink(s1, d_id, c_id, reason='stale_session_check')
            await s1.commit()

        self.assertFalse(stale_res['applied'])
        self.assertIn('conflicting_tmdb_id', stale_res['reasons'])

    async def test_finding_2_user_data_list_notes_and_concurrent_dispatching_job(self):
        """Preserves TrackedEntry fields + ListItem notes; refuses conflicting ListItem sort_order,
        concurrently-dispatching delivery jobs, and unmerged CASCADE dependents."""
        d_start = date(2024, 1, 5)
        d_finish = date(2024, 2, 10)
        t_changed = datetime(2024, 2, 10, 12, 0, 0)
        async with self.Session() as db:
            canon = Media(imdb_id='tt0133093', tmdb_id=603, media_type=MediaType.series, title='Matrix Series')
            dup = Media(imdb_id='tt0133093', tvdb_id=4444, media_type=MediaType.series, title='Matrix Series')
            ulist = List(user_id=self.user.id, name='Favorites')
            db.add_all([canon, dup, ulist])
            await db.flush()
            db.add_all([
                TrackedEntry(user_id=self.user.id, media_id=canon.id, status='completed', rating_mode='manual'),
                TrackedEntry(
                    user_id=self.user.id,
                    media_id=dup.id,
                    status='completed',
                    rating_mode='manual',
                    start_date=d_start,
                    start_date_source='manual',
                    finish_date=d_finish,
                    finish_date_source='manual',
                    season_scores={'1': 9.0},
                    manual_season_completions={'1': True},
                    status_source='local',
                    status_changed_at=t_changed,
                ),
                # Same list & same sort_order, personal note only on duplicate -> note MUST survive!
                ListItem(list_id=ulist.id, media_id=canon.id, sort_order=0, notes=None),
                ListItem(list_id=ulist.id, media_id=dup.id, sort_order=0, notes='Rewatch in 4K'),
                TrackingDeliveryJob(user_id=self.user.id, media_id=dup.id, state='queued', changes={'status': 'completed'}),
                ProviderMatch(user_id=self.user.id, provider='trakt', external_key='trakt:603', media_id=dup.id),
            ])
            await db.commit()
            c_id, d_id = canon.id, dup.id

        async with self.Session() as db:
            res = await apply_relink(db, d_id, c_id, reason='same_imdb_id')
            await db.commit()

        self.assertTrue(res['applied'])
        async with self.Session() as db:
            entry = await db.scalar(select(TrackedEntry).where(TrackedEntry.media_id == c_id))
            self.assertEqual(entry.start_date, d_start)
            self.assertEqual(entry.finish_date, d_finish)
            self.assertEqual(entry.season_scores, {'1': 9.0})
            self.assertEqual(entry.manual_season_completions, {'1': True})
            item = await db.scalar(select(ListItem).where(ListItem.media_id == c_id))
            self.assertEqual(item.notes, 'Rewatch in 4K')
            self.assertIsNotNone(await db.scalar(select(TrackingDeliveryJob).where(TrackingDeliveryJob.media_id == c_id)))
            self.assertIsNotNone(await db.scalar(select(ProviderMatch).where(ProviderMatch.media_id == c_id)))

        # Conflicting ListItem sort_order MUST be refused (preserving note and position)
        async with self.Session() as db:
            m1 = Media(imdb_id='tt9999992', media_type=MediaType.movie, title='Order Movie')
            m2 = Media(imdb_id='tt9999992', media_type=MediaType.movie, title='Order Movie')
            ulist2 = List(user_id=self.user.id, name='Ranked')
            db.add_all([m1, m2, ulist2])
            await db.flush()
            db.add_all([
                ListItem(list_id=ulist2.id, media_id=m1.id, sort_order=0, notes=None),
                ListItem(list_id=ulist2.id, media_id=m2.id, sort_order=5, notes='Keep this note'),
            ])
            await db.commit()
            m1_id, m2_id = m1.id, m2.id

        async with self.Session() as db:
            order_blocked = await apply_relink(db, m2_id, m1_id)
            await db.commit()
        self.assertFalse(order_blocked['applied'])
        self.assertIn('conflicting_list_item:sort_order', order_blocked['reasons'])

        # Concurrent job transitioning to 'dispatching' in another session MUST block relink
        async with self.Session() as db:
            j1 = Media(imdb_id='tt9999993', media_type=MediaType.movie, title='Sync Movie')
            j2 = Media(imdb_id='tt9999993', media_type=MediaType.movie, title='Sync Movie')
            db.add_all([j1, j2])
            await db.flush()
            job = TrackingDeliveryJob(user_id=self.user.id, media_id=j2.id, state='queued', changes={})
            db.add(job)
            await db.commit()
            j1_id, j2_id, job_id = j1.id, j2.id, job.id

        async with self.Session() as s1:
            # Prime s1 with stale queued job state
            stale_job = await s1.get(TrackingDeliveryJob, job_id)
            self.assertEqual(stale_job.state, 'queued')
            async with self.Session() as s2:
                active_job = await s2.get(TrackingDeliveryJob, job_id)
                active_job.state = 'dispatching'
                await s2.commit()
            job_blocked = await apply_relink(s1, j2_id, j1_id)
            await s1.commit()
        self.assertFalse(job_blocked['applied'])
        self.assertIn('active_sync_job_dispatching', job_blocked['reasons'])

        # Unmerged CASCADE dependent (Collection) MUST refuse relink
        async with self.Session() as db:
            k1 = Media(imdb_id='tt9999994', media_type=MediaType.movie, title='Coll Movie')
            k2 = Media(imdb_id='tt9999994', media_type=MediaType.movie, title='Coll Movie')
            db.add_all([k1, k2])
            await db.flush()
            db.add(Collection(user_id=self.user.id, media_id=k2.id))
            await db.commit()
            k1_id, k2_id = k1.id, k2.id

        async with self.Session() as db:
            coll_blocked = await apply_relink(db, k2_id, k1_id)
            await db.commit()
        self.assertFalse(coll_blocked['applied'])
        self.assertIn('dependent_rows_require_review:collections', coll_blocked['reasons'])

    async def test_finding_3_browse_sql_filters_before_pagination(self):
        """520 future games + 1 released game: Newest MUST return the released game."""
        async with self.Session() as db:
            entities = [
                CatalogueEntity(
                    kind='game',
                    name=f'Future Title {i}',
                    attributes={
                        'game_class': 'game',
                        'igdb_id': str(10000 + i),
                        'release_date': '2030-06-15',
                        'release_date_precision': 'day',
                        'rating_count': 10,
                        'genres': ['Action'],
                        'genre_filters': {'action': 'igdb.genre:4'},
                        'platforms': [{'id': '6', 'name': 'PC', 'group': 'PC'}],
                    },
                )
                for i in range(520)
            ]
            released = CatalogueEntity(
                kind='game',
                name='Released RPG Gem',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '20001',
                    'release_date': '2024-05-10',
                    'release_date_precision': 'day',
                    'rating_count': 50,
                    'genres': ['RPG'],
                    'genre_filters': {'rpg': 'igdb.genre:12'},
                    'platforms': [{'id': '167', 'name': 'PlayStation 5', 'group': 'PlayStation'}],
                },
            )
            db.add_all([*entities, released])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=e.id, namespace='igdb.game', external_id=e.attributes['igdb_id'], source='igdb')
                for e in [*entities, released]
            ])
            await db.commit()

        feed = await local_catalogue_feed(self.Session, 'newest', offset=0, released_before='2026-12-14')
        self.assertEqual([r['igdb_id'] for r in feed['data']['rows']], [20001])

        by_genre = await local_catalogue_feed(self.Session, 'popular', offset=0, genres=(12,), platforms=(167,))
        self.assertEqual([r['igdb_id'] for r in by_genre['data']['rows']], [20001])

    async def test_finding_4_removed_and_adult_games_filtered_on_cached_page_2(self):
        """Marking games removed or erotic AFTER loading page 1 MUST hide them on page 2."""
        async with self.Session() as db:
            ents = [
                CatalogueEntity(
                    kind='game',
                    name=f'Paged Game {idx}',
                    attributes={
                        'game_class': 'game',
                        'igdb_id': str(3000 + idx),
                        'release_date': '2024-01-01',
                        'rating_count': rating,
                        'is_erotic': False,
                    },
                )
                for idx, rating in enumerate((500, 400, 300, 200, 100), start=1)
            ]
            db.add_all(ents)
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=e.id, namespace='igdb.game', external_id=e.attributes['igdb_id'], source='igdb')
                for e in ents
            ])
            await db.commit()
            ent3_id, ent4_id = ents[2].id, ents[3].id

        with patch.object(settings, 'local_igdb_available', True):
            sources = GameBrowseSources(self.Session)
            browse = GameBrowse(sources)
            q = await filters(sources, category='popular')
            p1 = await browse.page(q, limit=2)
            self.assertEqual([r['igdb_id'] for r in p1['rows']], [3001, 3002])
            self.assertIsNotNone(p1['cursor'])

            async with self.Session() as db:
                e3 = await db.get(CatalogueEntity, ent3_id)
                e3.attributes = {**e3.attributes, 'source_active': False}
                e4 = await db.get(CatalogueEntity, ent4_id)
                e4.attributes = {**e4.attributes, 'is_erotic': True}
                await db.commit()

            p2 = await browse.page(q, limit=2, cursor=p1['cursor'])
            p2_ids = [r['igdb_id'] for r in p2['rows']]
            self.assertNotIn(3003, p2_ids)
            self.assertNotIn(3004, p2_ids)

    async def test_finding_5_and_12_exact_match_and_real_compiled_sql_explain(self):
        """Exact search finds 'Project Nova' among 1,500 'Project *' games, AND EXPLAIN on the
        ACTUAL compiled application SQLAlchemy queries (with joins, ordering, projections) after
        GIN pending-list cleanup performs ZERO Seq Scans."""
        async with self.Session() as db:
            for ddl in (
                "CREATE EXTENSION IF NOT EXISTS pg_trgm",
                "CREATE INDEX IF NOT EXISTS ix_catalogue_game_name_trgm ON catalogue_entities USING gin (name gin_trgm_ops) WHERE kind = 'game'",
                "CREATE INDEX IF NOT EXISTS ix_catalogue_game_lower_name ON catalogue_entities (lower(name)) WHERE kind = 'game'",
                "CREATE INDEX IF NOT EXISTS ix_catalogue_game_aliases_trgm ON catalogue_entities USING gin (((COALESCE(attributes->>'former_names', '') || ' ' || COALESCE(attributes->>'alternative_names', ''))) gin_trgm_ops) WHERE kind = 'game' AND (attributes ? 'former_names' OR attributes ? 'alternative_names')",
            ):
                await db.execute(text(ddl))
            ents = [
                CatalogueEntity(
                    kind='game',
                    name=f'Project Alpha {i:04d}',
                    attributes={'game_class': 'game', 'igdb_id': str(40000 + i), 'rating_count': 10},
                )
                for i in range(1500)
            ]
            nova = CatalogueEntity(
                kind='game',
                name='Project Nova',
                attributes={'game_class': 'game', 'igdb_id': '49999', 'rating_count': 0},
            )
            db.add_all([*ents, nova])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=e.id, namespace='igdb.game', external_id=e.attributes['igdb_id'], source='igdb')
                for e in [*ents, nova]
            ])
            await db.commit()
            # Clean GIN pending lists & update planner stats as after steady-state ingestion.
            await db.execute(text("SELECT gin_clean_pending_list('ix_catalogue_game_name_trgm')"))
            await db.execute(text("SELECT gin_clean_pending_list('ix_catalogue_game_aliases_trgm')"))
            await db.execute(text("ANALYZE catalogue_entities"))
            await db.execute(text("ANALYZE catalogue_identities"))

        res = await local_catalogue_feed(self.Session, 'popular', q='Project Nova')
        self.assertEqual([r['igdb_id'] for r in res['data']['rows'][:1]], [49999])

        # Run EXPLAIN (FORMAT JSON) on the EXACT compiled application SQL from build_game_text_branch_queries!
        branches = build_game_text_branch_queries('NonExistentTitleXYZ999')
        async with self.Session() as db:
            for name, stmt in branches:
                compiled = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={'literal_binds': True}))
                plan = (await db.execute(text(f'EXPLAIN (FORMAT JSON) {compiled}'))).scalar_one()
                self.assertFalse(
                    _has_seq_scan(plan[0]['Plan']),
                    f'Seq Scan in actual application branch {name}: {compiled}\nPlan: {plan}',
                )

    async def test_finding_6_facets_read_v1_cache(self):
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.Session() as db:
            db.add_all([
                MetadataSnapshot(
                    provider='igdb',
                    kind='game_browse_refs',
                    external_id='v1:genres',
                    payload={'rows': [{'id': 31, 'name': 'Adventure'}]},
                    coverage={},
                    fetched_at=now_naive,
                ),
                MetadataSnapshot(
                    provider='igdb',
                    kind='game_browse_refs',
                    external_id='v1:platforms',
                    payload={'rows': [{'id': 167, 'name': 'PlayStation 5', 'platform_family': {'name': 'PlayStation'}}]},
                    coverage={},
                    fetched_at=now_naive,
                ),
            ])
            await db.commit()

        facets = await local_facets(self.Session)
        self.assertEqual([g['id'] for g in facets['genres']], ['igdb.genre:31'])
        ps = next(g for g in facets['platform_groups'] if g['id'] == 'playstation')
        self.assertEqual([d['id'] for d in ps['devices']], ['igdb.platform:167'])

    async def test_finding_8_and_9_real_igdb_ingestion_expansion_mobile_pc_port_and_sellers(self):
        """Exercise ACTUAL catalogue.ingest_document(normalize_igdb(...)):
        - Ingested expansion (source=expansion -> target=base) IS searchable by exact title.
        - Orphan expansion (no parent) is rejected.
        - Mobile-origin game WITH verified PC port IS eligible (mobile_only=False).
        - True mobile-only game (Android only, no PC port) is rejected.
        - Standalone port is rejected.
        - sellers=True raises unavailable without verified Steam Top Sellers evidence."""
        raw_base = {
            'id': 6100,
            'slug': 'elden-chronicles',
            'name': 'Elden Chronicles',
            'game_type': {'id': 0, 'type': 'Main Game'},
            'platforms': [{'id': 6, 'name': 'PC (Microsoft Windows)'}],
        }
        raw_expansion = {
            'id': 6101,
            'slug': 'shadow-of-the-chronicles',
            'name': 'Shadow of the Chronicles',
            'game_type': {'id': 2, 'type': 'Expansion'},
            'platforms': [{'id': 6, 'name': 'PC (Microsoft Windows)'}],
            'parent_game': {'id': 6100, 'name': 'Elden Chronicles', 'game_type': {'id': 0, 'type': 'Main Game'}},
        }
        raw_orphan_exp = {
            'id': 6102,
            'slug': 'orphan-chronicles-exp',
            'name': 'Orphan Chronicles Exp',
            'game_type': {'id': 2, 'type': 'Expansion'},
            'platforms': [{'id': 6, 'name': 'PC (Microsoft Windows)'}],
        }
        raw_mobile_with_pc_port = {
            'id': 6103,
            'slug': 'mobile-to-pc-chronicles',
            'name': 'Mobile To PC Chronicles',
            'game_type': {'id': 0, 'type': 'Main Game'},
            'platforms': [{'id': 34, 'name': 'Android'}],
            'ports': [{'id': 6199, 'game_type': {'id': 11, 'type': 'Port'}, 'platforms': [{'id': 6, 'name': 'PC (Microsoft Windows)'}]}],
        }
        raw_mobile_only = {
            'id': 6104,
            'slug': 'phone-only-chronicles',
            'name': 'Phone Only Chronicles',
            'game_type': {'id': 0, 'type': 'Main Game'},
            'platforms': [{'id': 34, 'name': 'Android'}],
        }
        raw_standalone_port = {
            'id': 6105,
            'slug': 'standalone-port-chronicles',
            'name': 'Standalone Port Chronicles',
            'game_type': {'id': 11, 'type': 'Port'},
            'platforms': [{'id': 6, 'name': 'PC (Microsoft Windows)'}],
        }

        async with self.Session() as db:
            for raw in (raw_base, raw_expansion, raw_orphan_exp, raw_mobile_with_pc_port, raw_mobile_only, raw_standalone_port):
                await catalogue.ingest_document(db, normalize_igdb(raw), 'igdb')
            await db.commit()

        # Real-ingested expansion MUST be found by exact title!
        exp_search = await local_catalogue_feed(self.Session, 'popular', q='Shadow of the Chronicles')
        self.assertEqual([r['igdb_id'] for r in exp_search['data']['rows']], [6101])

        # Broad search over all ingested Chronicles titles verifies every eligibility rule
        all_search = await local_catalogue_feed(self.Session, 'popular', q='Chronicles')
        found_ids = [r['igdb_id'] for r in all_search['data']['rows']]
        self.assertIn(6100, found_ids)   # base game
        self.assertIn(6101, found_ids)   # verified-parent expansion
        self.assertIn(6103, found_ids)   # mobile-origin WITH verified PC port
        self.assertNotIn(6102, found_ids)  # orphan expansion
        self.assertNotIn(6104, found_ids)  # true mobile-only
        self.assertNotIn(6105, found_ids)  # standalone port

        # Hydration also accepts mobile-with-PC-port (6103) and rejects true mobile-only (6104) & port (6105)
        hydrated = await local_games(self.Session, identifiers=[6100, 6103, 6104, 6105])
        self.assertEqual(sorted(r['id'] for r in hydrated), [6100, 6103])

        # Finding #9: sellers=True raises unavailable without verified sales evidence
        with self.assertRaises(ProviderError) as ctx:
            await local_attention(self.Session, sellers=True)
        self.assertEqual(ctx.exception.code, 'unavailable')

    async def test_finding_7_11_screen_pagination_exact_alias_and_anime_visibility_through_browse_page(self):
        """Through ACTUAL browse_page():
        - 30 eligible movies paginate cleanly: Page 1 returns 24, Page 2 returns 6 (30/30 total).
        - Exact low-popularity TVDB alias returns through browse_page with zero TMDB calls.
        - English-language animated movie originating in Japan is excluded when show_anime=False
          and included when show_anime=True."""
        async with self.Session() as db:
            # 30 eligible movies matching 'Starlight Saga'
            movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Starlight Saga {i:02d}',
                    attributes={
                        'popularity': 40.0 + (30 - i),
                        'vote_count': 500,
                        'original_title': f'Starlight Saga {i:02d}',
                        'genres': [{'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [878],
                        'release_date': '2023-05-01',
                        'runtime': 110,
                    },
                )
                for i in range(1, 31)
            ]
            # Low-popularity movie with exact TVDB alias
            low_pop = CatalogueEntity(
                kind='movie',
                name='Obscure Festival Film',
                attributes={
                    'popularity': 0.2,
                    'vote_count': 4,
                    'original_title': 'Film de Festival',
                    'aliases': ['Seltener Festivaltitel'],
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'genre_ids': [18],
                    'release_date': '2021-05-01',
                    'runtime': 95,
                },
            )
            db.add_all([*movies, low_pop])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(80000 + idx), source='tmdb')
                for idx, m in enumerate(movies, start=1)
            ])
            db.add(CatalogueIdentity(entity_id=low_pop.id, namespace='tmdb.movie', external_id='88001', source='tmdb'))

            # English-language animated movie from Japan ingested via ACTUAL normalize_tmdb!
            jp_en_anime_raw = {
                'id': 88002,
                'title': 'Neon Kyoto English',
                'original_title': 'Neon Kyoto English',
                'original_language': 'en',
                'origin_country': ['JP'],
                'production_countries': [{'iso_3166_1': 'JP', 'name': 'Japan'}],
                'genres': [{'id': 16, 'name': 'Animation'}],
                'release_date': '2024-03-01',
                'runtime': 100,
            }
            anime_doc = normalize_tmdb(jp_en_anime_raw, 'movie')
            anime_doc['work']['attributes'].update({'popularity': 60.0, 'vote_count': 1200, 'genre_ids': [16]})
            await catalogue.ingest_document(db, anime_doc, 'tmdb')
            await db.commit()

        common_kwargs = dict(
            media_type='movie',
            key='fake-tmdb-key',
            genres=[],
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )

        with patch.object(settings, 'local_screen_search_enabled', True), \
             patch.object(ProviderHTTP, 'request', AsyncMock(side_effect=AssertionError('Zero TMDB calls'))), \
             patch('core.title_search.candidates', AsyncMock(side_effect=AssertionError('Zero TMDB search'))), \
             patch('core.tmdb.get_movie_light', AsyncMock(side_effect=AssertionError('Zero TMDB runtime calls'))):
            async with self.Session() as db:
                # 1. Full 2-page pagination for 30 movies: 24 on page 1 + 6 on page 2 = 30 distinct!
                p1 = await browse_page(db, self.user, term='Starlight Saga', page=1, source='', show_anime=True, **common_kwargs)
                self.assertEqual(p1['source'], 'local')
                self.assertEqual(len(p1['results']), 24)
                self.assertTrue(p1['has_more'])
                self.assertIsNotNone(p1['cursor'])

                p2 = await browse_page(
                    db,
                    self.user,
                    term='Starlight Saga',
                    page=2,
                    source=p1['source'],
                    cursor=decode_search_cursor(p1['cursor']),
                    show_anime=True,
                    **common_kwargs,
                )
                self.assertEqual(p2['source'], 'local')
                self.assertEqual(len(p2['results']), 6)
                self.assertFalse(p2['has_more'])
                all_tmdb_ids = {r['tmdb_id'] for r in p1['results']} | {r['tmdb_id'] for r in p2['results']}
                self.assertEqual(len(all_tmdb_ids), 30)

                # 2. Exact low-popularity TVDB alias returns through ACTUAL browse_page with zero TMDB calls!
                alias_page = await browse_page(
                    db,
                    self.user,
                    term='Seltener Festivaltitel',
                    page=1,
                    source='',
                    show_anime=True,
                    **common_kwargs,
                )
                self.assertEqual(alias_page['source'], 'local')
                self.assertEqual([r['tmdb_id'] for r in alias_page['results']], [88001])

                # 3. Anime visibility: English-language JP animated movie included when show_anime=True,
                #    excluded when show_anime=False!
                anime_on = await browse_page(
                    db,
                    self.user,
                    term='Neon Kyoto English',
                    page=1,
                    source='',
                    show_anime=True,
                    **common_kwargs,
                )
                self.assertEqual([r['tmdb_id'] for r in anime_on['results']], [88002])

            # When show_anime=False, local-first excludes the anime movie (0 local results),
            # so browse_page with source='local' returns empty (never leaks anime)!
            async with self.Session() as db:
                anime_off = await browse_page(
                    db,
                    self.user,
                    term='Neon Kyoto English',
                    page=1,
                    source='local',
                    show_anime=False,
                    **common_kwargs,
                )
                self.assertEqual(anime_off['results'], [])

    async def test_round3_finding_1_catalogue_legacy_link_transferred_and_conflicts_refused(self):
        """When only the duplicate Media has a CatalogueLegacyLink, relinking transfers it to
        the surviving Media instead of orphaning the catalogue association."""
        async with self.Session() as db:
            ent = CatalogueEntity(kind='movie', name='Linked Movie', attributes={})
            db.add(ent)
            await db.flush()
            canon = Media(tmdb_id=91001, media_type=MediaType.movie, title='Linked Movie')
            dup = Media(tmdb_id=91001, media_type=MediaType.movie, title='Linked Movie')
            db.add_all([canon, dup])
            await db.flush()
            db.add(CatalogueLegacyLink(media_id=dup.id, entity_id=ent.id))
            await db.commit()
            c_id, d_id, ent_id = canon.id, dup.id, ent.id

        async with self.Session() as db:
            res = await apply_relink(db, d_id, c_id, reason='same_tmdb_transfer_link')
            await db.commit()

        self.assertTrue(res['applied'])
        async with self.Session() as db:
            survived_link = await db.get(CatalogueLegacyLink, c_id)
            self.assertIsNotNone(survived_link)
            self.assertEqual(survived_link.entity_id, ent_id)
            self.assertIsNone(await db.get(CatalogueLegacyLink, d_id))

        # Distinct CatalogueEntity links on canon vs dup MUST refuse relink
        async with self.Session() as db:
            e1 = CatalogueEntity(kind='movie', name='Split A', attributes={})
            e2 = CatalogueEntity(kind='movie', name='Split B', attributes={})
            m1 = Media(tmdb_id=91002, media_type=MediaType.movie, title='Split A')
            m2 = Media(tmdb_id=91002, media_type=MediaType.movie, title='Split B')
            db.add_all([e1, e2, m1, m2])
            await db.flush()
            db.add_all([
                CatalogueLegacyLink(media_id=m1.id, entity_id=e1.id),
                CatalogueLegacyLink(media_id=m2.id, entity_id=e2.id),
            ])
            await db.commit()
            m1_id, m2_id = m1.id, m2.id

        async with self.Session() as db:
            blocked = await apply_relink(db, m2_id, m1_id)
            await db.commit()
        self.assertFalse(blocked['applied'])
        self.assertIn('conflicting_catalogue_link', blocked['reasons'])

    async def test_round3_finding_2_320_movie_pagination_zero_duplicates_zero_missing(self):
        """With 320 eligible movies (varying popularity vs title-match rank), paginating through
        browse_page returns all 320 unique movies with 0 duplicates and 0 missing."""
        async with self.Session() as db:
            movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Cosmic Drift Part {i:03d}' if i <= 300 else f'Cosmic Drift {i:03d}',
                    attributes={
                        'popularity': 350.0 - i,
                        'vote_count': 400,
                        'original_title': f'Cosmic Drift {i:03d}',
                        'genres': [{'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [878],
                        'release_date': '2023-05-01',
                        'runtime': 105,
                    },
                )
                for i in range(1, 321)
            ]
            db.add_all(movies)
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(92000 + idx), source='tmdb')
                for idx, m in enumerate(movies, start=1)
            ])
            await db.commit()

        common_kwargs = dict(
            term='Cosmic Drift',
            media_type='movie',
            show_anime=True,
            key='fake-tmdb-key',
            genres=[],
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )

        seen_ids = []
        with patch.object(settings, 'local_screen_search_enabled', True), \
             patch('core.title_search.candidates', AsyncMock(side_effect=AssertionError('Zero TMDB search'))):
            async with self.Session() as db:
                page_num = 1
                source = ''
                cursor = None
                while True:
                    res = await browse_page(db, self.user, page=page_num, source=source, cursor=cursor, **common_kwargs)
                    seen_ids.extend(r['tmdb_id'] for r in res['results'])
                    if not res['has_more']:
                        break
                    page_num += 1
                    source = res['source']
                    cursor = decode_search_cursor(res['cursor'])
                    self.assertLessEqual(page_num, 20)

        self.assertEqual(len(seen_ids), 320, 'Must return all 320 movies')
        self.assertEqual(len(set(seen_ids)), 320, 'Must contain 0 duplicates and 0 missing')

    async def test_round3_finding_3_and_4_legacy_pagination_and_exact_alias_search_rank(self):
        """(3) 30 legacy-only Media movies paginate cleanly across page 1 (24) and page 2 (6)
        even with local_screen_search_enabled=True.
        (4) An exact TVDB alias retains a high search_rank (> 25.0, not 0.000) in browse_page."""
        async with self.Session() as db:
            # 30 legacy-only Media movies (NOT in CatalogueEntity)
            legacy_movies = [
                Media(
                    tmdb_id=95000 + i,
                    media_type=MediaType.movie,
                    title=f'Legacy Classic {i:02d}',
                    release_date='2020-01-01',
                    runtime=100,
                    tmdb_data={'popularity': 30.0, 'vote_count': 400, 'genres': [{'id': 18, 'name': 'Drama'}]},
                )
                for i in range(1, 31)
            ]
            db.add_all(legacy_movies)

            # Exact alias movie + partial title match movie in CatalogueEntity
            exact_alias_ent = CatalogueEntity(
                kind='movie',
                name='Spirited Away',
                attributes={
                    'popularity': 40.0,
                    'vote_count': 1000,
                    'original_title': 'Sen to Chihiro',
                    'aliases': ['Chihiros Reise ins Zauberland'],
                    'genres': [{'id': 16, 'name': 'Animation'}],
                    'genre_ids': [16],
                    'release_date': '2001-07-20',
                    'runtime': 125,
                },
            )
            partial_ent = CatalogueEntity(
                kind='movie',
                name='Chihiros Reise ins Zauberland Making Of Documentary',
                attributes={
                    'popularity': 20.0,
                    'vote_count': 300,
                    'original_title': 'Chihiros Reise ins Zauberland Making Of Documentary',
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'genre_ids': [18],
                    'release_date': '2002-01-01',
                    'runtime': 60,
                },
            )
            db.add_all([exact_alias_ent, partial_ent])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=exact_alias_ent.id, namespace='tmdb.movie', external_id='96001', source='tmdb'),
                CatalogueIdentity(entity_id=partial_ent.id, namespace='tmdb.movie', external_id='96002', source='tmdb'),
            ])
            await db.commit()

        common_kwargs = dict(
            media_type='movie',
            show_anime=True,
            key=None,
            genres=[],
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )

        with patch.object(settings, 'local_screen_search_enabled', True):
            async with self.Session() as db:
                # (3) Legacy Media pagination: 24 on page 1 + 6 on page 2 = 30
                lp1 = await browse_page(db, self.user, term='Legacy Classic', page=1, source='local', **common_kwargs)
                self.assertEqual(len(lp1['results']), 24)
                self.assertTrue(lp1['has_more'])
                self.assertIsNone(lp1['cursor'])

                lp2 = await browse_page(db, self.user, term='Legacy Classic', page=2, source='local', **common_kwargs)
                self.assertEqual(len(lp2['results']), 6)
                self.assertFalse(lp2['has_more'])
                self.assertEqual(len({r['tmdb_id'] for r in lp1['results']} | {r['tmdb_id'] for r in lp2['results']}), 30)

                # (4) Exact alias keeps full exact search_rank (> 25.0) and beats partial match!
                ap = await browse_page(
                    db,
                    self.user,
                    term='Chihiros Reise ins Zauberland',
                    page=1,
                    source='',
                    **{**common_kwargs, 'key': 'fake-tmdb-key'},
                )
                by_id = {r['tmdb_id']: r for r in ap['results']}
                self.assertIn(96001, by_id)
                self.assertGreater(by_id[96001]['search_rank'], 25.0)
                self.assertEqual(ap['results'][0]['tmdb_id'], 96001)

    async def test_round4_finding_1_conflicting_transferred_catalogue_link_refused(self):
        """When only the duplicate Media has a CatalogueLegacyLink, its CatalogueEntity's
        provider IDs MUST NOT conflict with the surviving Media row (e.g. 30002 vs 30003)."""
        async with self.Session() as db:
            wrong_ent = CatalogueEntity(kind='movie', name='Wrong Catalogue Movie', attributes={})
            db.add(wrong_ent)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=wrong_ent.id, namespace='tmdb.movie', external_id='30003', source='tmdb'))

            # Surviving canonical has tmdb_id=30002; duplicate shares imdb_id but links to entity with tmdb_id=30003!
            canon = Media(tmdb_id=30002, imdb_id='tt0030002', media_type=MediaType.movie, title='Surviving Movie')
            dup = Media(tmdb_id=None, imdb_id='tt0030002', media_type=MediaType.movie, title='Surviving Movie')
            db.add_all([canon, dup])
            await db.flush()
            db.add(CatalogueLegacyLink(media_id=dup.id, entity_id=wrong_ent.id))
            await db.commit()
            c_id, d_id = canon.id, dup.id

        async with self.Session() as db:
            res = await apply_relink(db, d_id, c_id, reason='conflicting_link_transfer')
            await db.commit()

        self.assertFalse(res['applied'])
        self.assertIn('conflicting_transferred_catalogue_identity:tmdb.movie', res['reasons'])
        async with self.Session() as db:
            self.assertIsNone(await db.get(CatalogueLegacyLink, c_id))
            self.assertIsNotNone(await db.get(CatalogueLegacyLink, d_id))

    async def test_round4_finding_2_mixed_legacy_and_catalogue_preserves_exact_legacy_title(self):
        """An exact legacy Media title MUST NOT disappear when a partial CatalogueEntity title matches."""
        async with self.Session() as db:
            # Exact match ONLY in legacy Media
            db.add(
                Media(
                    tmdb_id=97001,
                    media_type=MediaType.movie,
                    title='Velvet Horizon',
                    release_date='2022-04-01',
                    runtime=110,
                    tmdb_data={'popularity': 35.0, 'vote_count': 400, 'genres': [{'id': 18, 'name': 'Drama'}]},
                )
            )
            # Partial match in CatalogueEntity
            cat_ent = CatalogueEntity(
                kind='movie',
                name='Velvet Horizon Chronicles Part Two',
                attributes={
                    'popularity': 45.0,
                    'vote_count': 500,
                    'original_title': 'Velvet Horizon Chronicles Part Two',
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'genre_ids': [18],
                    'release_date': '2023-06-01',
                    'runtime': 105,
                },
            )
            db.add(cat_ent)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=cat_ent.id, namespace='tmdb.movie', external_id='97002', source='tmdb'))
            await db.commit()

        with patch.object(settings, 'local_screen_search_enabled', True), \
             patch('core.title_search.candidates', AsyncMock(side_effect=AssertionError('Zero TMDB calls'))):
            async with self.Session() as db:
                res = await browse_page(
                    db,
                    self.user,
                    term='Velvet Horizon',
                    media_type='movie',
                    page=1,
                    source='',
                    show_anime=True,
                    key='fake-tmdb-key',
                    genres=[],
                    start=None,
                    end=None,
                    status='',
                    provider=None,
                    region='US',
                    sort='popular',
                    min_runtime=30,
                    excluded_genres=[],
                    min_score=0,
                    min_votes=250,
                    min_popularity=14,
                    audience_curation=True,
                )
        ids = [r['tmdb_id'] for r in res['results']]
        self.assertIn(97001, ids, 'Exact legacy Media title must be preserved alongside catalogue partial match')
        self.assertIn(97002, ids)
        self.assertEqual(ids[0], 97001, 'Exact legacy title should rank #1')

    async def test_round4_finding_3_exact_alias_not_crowded_out_by_320_partial_aliases(self):
        """With 320 partial aliases followed by 1 exact alias, exact alias MUST still be found."""
        async with self.Session() as db:
            partials = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Generic Movie {i:03d}',
                    attributes={
                        'popularity': 60.0 + (320 - i) * 0.1,
                        'vote_count': 500,
                        'aliases': [f'Emerald Dawn Extended Cut {i:03d}'],
                        'genres': [{'id': 18, 'name': 'Drama'}],
                        'genre_ids': [18],
                        'release_date': '2020-01-01',
                        'runtime': 100,
                    },
                )
                for i in range(1, 321)
            ]
            exact_ent = CatalogueEntity(
                kind='movie',
                name='Unrelated Canonical Name',
                attributes={
                    'popularity': 0.3,
                    'vote_count': 5,
                    'aliases': ['Emerald Dawn'],
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'genre_ids': [18],
                    'release_date': '2021-01-01',
                    'runtime': 95,
                },
            )
            db.add_all([*partials, exact_ent])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=e.id, namespace='tmdb.movie', external_id=str(98000 + idx), source='tmdb')
                for idx, e in enumerate(partials, start=1)
            ])
            db.add(CatalogueIdentity(entity_id=exact_ent.id, namespace='tmdb.movie', external_id='98999', source='tmdb'))
            await db.commit()

        async with self.Session() as db:
            hits = await search_local_screen_catalogue(db, 'Emerald Dawn', media_type='movie', tier1_only=True)
            self.assertEqual(hits[0]['tmdb_id'], 98999)

    async def test_round4_finding_4_mid_pagination_insert_and_510_filtered_to_11(self):
        """(4a) Inserting a higher-ranked movie between page 1 and page 2 MUST NOT duplicate
        a page-1 movie onto page 2 (tested across separate sessions).
        (4b) Filtering 510 movies down to 11 eligible titles MUST return all 11 (not 1)."""
        async with self.Session() as db:
            # 30 movies for mid-pagination insert test
            paged_movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Solar Echo {i:02d}',
                    attributes={
                        'popularity': 50.0 + (30 - i),
                        'vote_count': 500,
                        'original_title': f'Solar Echo {i:02d}',
                        'genres': [{'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [878],
                        'release_date': '2023-05-01',
                        'runtime': 100,
                    },
                )
                for i in range(1, 31)
            ]
            # 510 movies where 499 fail genre=27 (Horror) and 11 pass genre=27
            filtered_movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Nightfall Vault {i:03d}',
                    attributes={
                        'popularity': 90.0 - i * 0.05 if i <= 499 else 20.0,
                        'vote_count': 500,
                        'original_title': f'Nightfall Vault {i:03d}',
                        'genres': [{'id': 35, 'name': 'Comedy'}] if i <= 499 else [{'id': 27, 'name': 'Horror'}],
                        'genre_ids': [35] if i <= 499 else [27],
                        'release_date': '2023-05-01',
                        'runtime': 100,
                    },
                )
                for i in range(1, 511)
            ]
            db.add_all([*paged_movies, *filtered_movies])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(99000 + idx), source='tmdb')
                for idx, m in enumerate(paged_movies, start=1)
            ])
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(100000 + idx), source='tmdb')
                for idx, m in enumerate(filtered_movies, start=1)
            ])
            await db.commit()

        common_kwargs = dict(
            media_type='movie',
            show_anime=True,
            key='fake-tmdb-key',
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )

        with patch.object(settings, 'local_screen_search_enabled', True), \
             patch('core.title_search.candidates', AsyncMock(side_effect=AssertionError('Zero TMDB calls'))):
            # (4a) Page 1 in session 1
            async with self.Session() as s1:
                p1 = await browse_page(s1, self.user, term='Solar Echo', page=1, source='', genres=[], **common_kwargs)
            p1_ids = [r['tmdb_id'] for r in p1['results']]
            self.assertEqual(len(p1_ids), 24)
            self.assertTrue(p1['has_more'])

            # Insert a brand-new HIGHER-RANKED movie between page 1 and page 2!
            async with self.Session() as s_ins:
                top_new = CatalogueEntity(
                    kind='movie',
                    name='Solar Echo',
                    attributes={
                        'popularity': 999.0,
                        'vote_count': 50000,
                        'original_title': 'Solar Echo',
                        'genres': [{'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [878],
                        'release_date': '2024-01-01',
                        'runtime': 120,
                    },
                )
                s_ins.add(top_new)
                await s_ins.flush()
                s_ins.add(CatalogueIdentity(entity_id=top_new.id, namespace='tmdb.movie', external_id='99999', source='tmdb'))
                await s_ins.commit()

            # Page 2 in session 2 MUST NOT duplicate any movie from page 1!
            async with self.Session() as s2:
                p2 = await browse_page(
                    s2,
                    self.user,
                    term='Solar Echo',
                    page=2,
                    source=p1['source'],
                    cursor=decode_search_cursor(p1['cursor']),
                    genres=[],
                    **common_kwargs,
                )
            p2_ids = [r['tmdb_id'] for r in p2['results']]
            self.assertEqual(len(p2_ids), 6)
            self.assertEqual(set(p1_ids) & set(p2_ids), set(), 'Mid-pagination insert must not duplicate page-1 movies')

            # (4b) 510 movies filtered by genre=27 down to 11 eligible -> MUST return all 11!
            async with self.Session() as s3:
                flt_page = await browse_page(
                    s3,
                    self.user,
                    term='Nightfall Vault',
                    page=1,
                    source='',
                    genres=[27],
                    **common_kwargs,
                )
            self.assertEqual(len(flt_page['results']), 11)
            self.assertFalse(flt_page['partial'])
            self.assertFalse(flt_page['has_more'])

    async def test_round5_finding_1_live_visibility_anime_reclass_and_catalogue_adult_override(self):
        """(1a) A movie reclassified as anime after page 1 MUST be excluded on page 2 with show_anime=False.
        (1b) A CatalogueEntity marked adult=True MUST block its stale unrestricted legacy Media record."""
        async with self.Session() as db:
            # 30 non-anime movies matching 'Nebula Drift'
            drift_movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Nebula Drift {i:02d}',
                    attributes={
                        'popularity': 60.0 - i,
                        'vote_count': 500,
                        'original_title': f'Nebula Drift {i:02d}',
                        'original_language': 'en',
                        'origin_countries': ['US'],
                        'genres': [{'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [878],
                        'release_date': '2023-06-01',
                        'runtime': 100,
                    },
                )
                for i in range(1, 31)
            ]
            # Catalogue adult=True paired with stale legacy Media(adult=False) — unified path
            adult_cat = CatalogueEntity(
                kind='movie',
                name='Shadow Harbor',
                attributes={
                    'adult': True,
                    'popularity': 80.0,
                    'vote_count': 600,
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'genre_ids': [18],
                    'release_date': '2023-06-01',
                    'runtime': 100,
                },
            )
            clean_cat = CatalogueEntity(
                kind='movie',
                name='Shadow Harbor Dawn',
                attributes={
                    'adult': False,
                    'popularity': 40.0,
                    'vote_count': 500,
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'genre_ids': [18],
                    'release_date': '2023-06-01',
                    'runtime': 100,
                },
            )
            # Catalogue adult=True paired with stale legacy Media(adult=False) — legacy-only fallback path
            adult_only_cat = CatalogueEntity(
                kind='movie',
                name='Velvet Mirage',
                attributes={
                    'adult': True,
                    'popularity': 80.0,
                    'vote_count': 600,
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'genre_ids': [18],
                    'release_date': '2023-06-01',
                    'runtime': 100,
                },
            )
            stale_media_unified = Media(
                tmdb_id=101999,
                media_type=MediaType.movie,
                title='Shadow Harbor',
                adult=False,
                release_date='2023-06-01',
                runtime=100,
                tmdb_data={'popularity': 80.0, 'vote_count': 600, 'adult': False, 'genres': [{'id': 18, 'name': 'Drama'}]},
            )
            stale_media_legacy = Media(
                tmdb_id=101997,
                media_type=MediaType.movie,
                title='Velvet Mirage',
                adult=False,
                release_date='2023-06-01',
                runtime=100,
                tmdb_data={'popularity': 80.0, 'vote_count': 600, 'adult': False, 'genres': [{'id': 18, 'name': 'Drama'}]},
            )
            db.add_all([*drift_movies, adult_cat, clean_cat, adult_only_cat, stale_media_unified, stale_media_legacy])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(101000 + idx), source='tmdb')
                for idx, m in enumerate(drift_movies, start=1)
            ])
            db.add_all([
                CatalogueIdentity(entity_id=adult_cat.id, namespace='tmdb.movie', external_id='101999', source='tmdb'),
                CatalogueIdentity(entity_id=clean_cat.id, namespace='tmdb.movie', external_id='101998', source='tmdb'),
                CatalogueIdentity(entity_id=adult_only_cat.id, namespace='tmdb.movie', external_id='101997', source='tmdb'),
            ])
            reclass_entity_id = drift_movies[24].id  # #25 -> lands on page 2
            await db.commit()

        common_kwargs = dict(
            media_type='movie',
            show_anime=False,
            key='fake-tmdb-key',
            genres=[],
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )

        with patch.object(settings, 'local_screen_search_enabled', True), \
             patch('core.title_search.candidates', AsyncMock(side_effect=AssertionError('Zero TMDB calls'))):
            # (1a) Page 1 before reclassification
            async with self.Session() as s1:
                p1 = await browse_page(s1, self.user, term='Nebula Drift', page=1, source='', **common_kwargs)
            self.assertEqual(len(p1['results']), 24)
            self.assertTrue(p1['has_more'])

            # Reclassify movie #25 (tmdb_id=101025) as Japanese anime between page 1 and page 2
            async with self.Session() as s_upd:
                ent = await s_upd.get(CatalogueEntity, reclass_entity_id)
                ent.attributes = {
                    **ent.attributes,
                    'original_language': 'ja',
                    'origin_countries': ['JP'],
                    'genres': [{'id': 16, 'name': 'Animation'}],
                    'genre_ids': [16],
                }
                await s_upd.commit()

            # Page 2 with show_anime=False MUST exclude tmdb_id=101025!
            async with self.Session() as s2:
                p2 = await browse_page(
                    s2,
                    self.user,
                    term='Nebula Drift',
                    page=2,
                    source=p1['source'],
                    cursor=decode_search_cursor(p1['cursor']),
                    **common_kwargs,
                )
            p2_ids = {r['tmdb_id'] for r in p2['results']}
            self.assertNotIn(101025, p2_ids, 'Reclassified anime must be excluded on page 2')
            self.assertEqual(len(p2_ids), 5)

            # (1b) Adult CatalogueEntity overrides stale non-adult legacy Media in unified search
            async with self.Session() as s3:
                sh = await browse_page(s3, self.user, term='Shadow Harbor', page=1, source='', **common_kwargs)
            sh_ids = {r['tmdb_id'] for r in sh['results']}
            self.assertNotIn(101999, sh_ids, 'Adult catalogue title must not leak through stale legacy Media')
            self.assertIn(101998, sh_ids)

            # (1b-legacy) Adult CatalogueEntity overrides stale non-adult legacy Media in legacy-only fallback
            async with self.Session() as s4:
                vm = await browse_page(
                    s4, self.user, term='Velvet Mirage', page=1, source='local',
                    **{**common_kwargs, 'key': None},
                )
            self.assertEqual(vm['results'], [], 'Adult catalogue title must not leak via legacy fallback')

    async def test_round5_finding_2_cursor_scoped_to_query_filters_visibility_and_viewer(self):
        """A search cursor from one query/filter/visibility/viewer MUST be rejected for any other."""
        async with self.Session() as db:
            movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Universe Pulse {i:02d}',
                    attributes={
                        'popularity': 60.0 - i,
                        'vote_count': 500,
                        'genres': [{'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [878],
                        'release_date': '2023-05-01',
                        'runtime': 100,
                    },
                )
                for i in range(1, 31)
            ]
            db.add_all(movies)
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(102000 + idx), source='tmdb')
                for idx, m in enumerate(movies, start=1)
            ])
            await db.commit()

        base_kwargs = dict(
            term='Universe Pulse',
            media_type='movie',
            show_anime=True,
            key='fake-tmdb-key',
            genres=[],
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )

        with patch.object(settings, 'local_screen_search_enabled', True):
            async with self.Session() as db:
                p1 = await browse_page(db, self.user, page=1, source='', **base_kwargs)
                raw_cursor = p1['cursor']
                self.assertIsNotNone(raw_cursor)
                self.assertLessEqual(len(raw_cursor), 160)
                decoded = decode_search_cursor(raw_cursor)

                # Different query
                with self.assertRaises(InvalidSearchCursor):
                    await browse_page(db, self.user, page=2, source='local', cursor=decoded, **{**base_kwargs, 'term': 'Different Title'})
                # Different genre filter
                with self.assertRaises(InvalidSearchCursor):
                    await browse_page(db, self.user, page=2, source='local', cursor=decoded, **{**base_kwargs, 'genres': [28]})
                # Different visibility policy
                with self.assertRaises(InvalidSearchCursor):
                    await browse_page(db, self.user, page=2, source='local', cursor=decoded, **{**base_kwargs, 'show_anime': False})
                # Different viewer
                with self.assertRaises(InvalidSearchCursor):
                    await browse_page(db, self.other, page=2, source='local', cursor=decoded, **base_kwargs)
                # Different media_type
                with self.assertRaises(InvalidSearchCursor):
                    await browse_page(db, self.user, page=2, source='local', cursor=decoded, **{**base_kwargs, 'media_type': 'series'})
                # Tampered signature
                tampered = raw_cursor[:-1] + ('0' if raw_cursor[-1] != '0' else '1')
                with self.assertRaises(InvalidSearchCursor):
                    await browse_page(db, self.user, page=2, source='local', cursor=decode_search_cursor(tampered), **base_kwargs)

    async def test_round5_finding_3_single_connection_pool_and_zero_db_writes(self):
        """Multi-page local search MUST run on a single-connection pool (pool_size=1, max_overflow=0)
        with zero extra sessions, zero timeouts, and zero screen_search_win snapshot writes."""
        async with self.Session() as db:
            movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Pool Check {i:02d}',
                    attributes={
                        'popularity': 60.0 - i,
                        'vote_count': 500,
                        'genres': [{'id': 18, 'name': 'Drama'}],
                        'genre_ids': [18],
                        'release_date': '2023-05-01',
                        'runtime': 100,
                    },
                )
                for i in range(1, 31)
            ]
            db.add_all(movies)
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(102500 + idx), source='tmdb')
                for idx, m in enumerate(movies, start=1)
            ])
            await db.commit()

        single_engine = create_async_engine(
            getattr(self, 'database_url', fixture.URL),
            pool_size=1,
            max_overflow=0,
            pool_timeout=2,
            connect_args={'server_settings': {'search_path': f'{self.schema},public'}},
        )
        SingleSession = async_sessionmaker(single_engine, expire_on_commit=False)
        common_kwargs = dict(
            term='Pool Check',
            media_type='movie',
            show_anime=True,
            key='fake-tmdb-key',
            genres=[],
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )
        try:
            with patch.object(settings, 'local_screen_search_enabled', True):
                async with SingleSession() as db:
                    p1 = await browse_page(db, self.user, page=1, source='', **common_kwargs)
                    self.assertEqual(len(p1['results']), 24)
                    self.assertTrue(p1['has_more'])
                    p2 = await browse_page(
                        db,
                        self.user,
                        page=2,
                        source=p1['source'],
                        cursor=decode_search_cursor(p1['cursor']),
                        **common_kwargs,
                    )
                    self.assertEqual(len(p2['results']), 6)
                    self.assertFalse(p2['has_more'])
                    win_count = await db.scalar(
                        select(text('count(*)')).select_from(MetadataSnapshot).where(
                            MetadataSnapshot.kind == 'screen_search_win'
                        )
                    )
                    self.assertEqual(win_count, 0, 'Stateless keyset pagination must not write snapshot windows')
        finally:
            await single_engine.dispose()

    async def test_round5_finding_4_mixed_legacy_and_catalogue_zero_cross_page_duplicates(self):
        """A TMDB movie present in BOTH legacy Media and CatalogueEntity MUST appear exactly once
        across page 1 and page 2 (never duplicated across pages)."""
        async with self.Session() as db:
            movies = [
                CatalogueEntity(
                    kind='movie',
                    name=f'Prism Gate {i:02d}',
                    attributes={
                        'popularity': 60.0 - i,
                        'vote_count': 500,
                        'genres': [{'id': 878, 'name': 'Science Fiction'}],
                        'genre_ids': [878],
                        'release_date': '2023-05-01',
                        'runtime': 100,
                    },
                )
                for i in range(1, 31)
            ]
            # Duplicate TMDB movie #30 (lowest popularity -> lands on page 2) also exists in legacy Media!
            dup_legacy = Media(
                tmdb_id=103030,
                media_type=MediaType.movie,
                title='Prism Gate 30',
                release_date='2023-05-01',
                runtime=100,
                tmdb_data={'popularity': 30.0, 'vote_count': 500, 'genres': [{'id': 878, 'name': 'Science Fiction'}]},
            )
            db.add_all([*movies, dup_legacy])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=m.id, namespace='tmdb.movie', external_id=str(103000 + idx), source='tmdb')
                for idx, m in enumerate(movies, start=1)
            ])
            dup_media_id = dup_legacy.id
            await db.commit()

        common_kwargs = dict(
            term='Prism Gate',
            media_type='movie',
            show_anime=True,
            key='fake-tmdb-key',
            genres=[],
            start=None,
            end=None,
            status='',
            provider=None,
            region='US',
            sort='popular',
            min_runtime=30,
            excluded_genres=[],
            min_score=0,
            min_votes=250,
            min_popularity=14,
            audience_curation=True,
        )

        with patch.object(settings, 'local_screen_search_enabled', True):
            async with self.Session() as db:
                p1 = await browse_page(db, self.user, page=1, source='', **common_kwargs)
                p2 = await browse_page(
                    db,
                    self.user,
                    page=2,
                    source=p1['source'],
                    cursor=decode_search_cursor(p1['cursor']),
                    **common_kwargs,
                )

        all_rows = p1['results'] + p2['results']
        all_ids = [r['tmdb_id'] for r in all_rows]
        self.assertEqual(len(all_ids), 30)
        self.assertEqual(len(set(all_ids)), 30, 'Same TMDB movie must not appear on both page 1 and page 2')
        self.assertEqual(all_ids.count(103030), 1)
        matched = next(r for r in all_rows if r['tmdb_id'] == 103030)
        self.assertEqual(matched['id'], dup_media_id)

    async def test_round5_finding_5_expired_cursor_explicitly_rejected_no_silent_rebuild(self):
        """An expired keyset cursor MUST raise ExpiredSearchCursor rather than silently rebuilding."""
        past = time.time() - 3600
        scope = screen_search_scope(
            term='Expired Check',
            media_type='movie',
            filters={'sort': 'popular', 'genres': [], 'audience_curation': True},
            show_anime=True,
            viewer_id=self.user.id,
        )
        expired_token = encode_keyset_cursor(scope, (50000, 40000, 500, 104001), ttl_seconds=900, now=past)

        # Decode at current wall-clock time rejects immediately
        with self.assertRaises(ExpiredSearchCursor):
            decode_search_cursor(expired_token)

        # Even if decoded before expiry, passing into browse_page after expiry raises ExpiredSearchCursor
        decoded_earlier = decode_search_cursor(expired_token, now=past + 10)
        with patch.object(settings, 'local_screen_search_enabled', True):
            async with self.Session() as db:
                with self.assertRaises(ExpiredSearchCursor):
                    await browse_page(
                        db,
                        self.user,
                        term='Expired Check',
                        media_type='movie',
                        page=2,
                        source='local',
                        cursor=decoded_earlier,
                        show_anime=True,
                        key='fake-tmdb-key',
                        genres=[],
                        start=None,
                        end=None,
                        status='',
                        provider=None,
                        region='US',
                        sort='popular',
                        min_runtime=30,
                        excluded_genres=[],
                        min_score=0,
                        min_votes=250,
                        min_popularity=14,
                        audience_curation=True,
                    )


if __name__ == '__main__':
    unittest.main()
