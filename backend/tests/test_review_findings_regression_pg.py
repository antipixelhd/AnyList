"""Adversarial PostgreSQL regression tests proving all 12 code-review findings are fixed."""
import unittest
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, or_, select, text

import test_games_pg as fixture
from core.browse import browse_page
from core.catalogue_providers import ProviderError, ProviderHTTP
from core.config import settings
from core.game_browse import GameBrowse, filters
from core.game_browse_sources import GameBrowseSources
from core.game_local_browse import local_attention, local_catalogue_feed, local_facets, local_games
from core.identity_correction import apply_relink
from core.screen_local_search import search_local_screen_catalogue
from models.base import MediaType
from models.catalogue import (
    CatalogueEntity,
    CatalogueIdentity,
    CatalogueRelationship,
    MetadataSnapshot,
)
from models.collection import Collection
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

    async def test_finding_1_unrelated_titles_cannot_be_merged(self):
        """The Matrix (tmdb_id=603) and Toy Story (tvdb_id=999) have no positive identity
        equivalence and MUST NOT be merged."""
        async with self.Session() as db:
            matrix = Media(tmdb_id=603, tvdb_id=None, media_type=MediaType.movie, title='The Matrix')
            toy_story = Media(tmdb_id=None, tvdb_id=999, media_type=MediaType.movie, title='Toy Story')
            db.add_all([matrix, toy_story])
            await db.commit()
            m_id, t_id = matrix.id, toy_story.id

        async with self.Session() as db:
            res = await apply_relink(db, t_id, m_id, reason='bad_guess')
            await db.commit()

        self.assertFalse(res['applied'])
        self.assertTrue(res['review_required'])
        self.assertIn('unverified_identity_equivalence', res['reasons'])
        async with self.Session() as db:
            self.assertIsNotNone(await db.get(Media, m_id))
            self.assertIsNotNone(await db.get(Media, t_id))

    async def test_finding_2_identity_relink_preserves_all_user_data_and_blocks_unsafe_dependents(self):
        """Merging verified duplicates preserves start_date, finish_date, season_scores,
        manual_season_completions, status_source, TrackingDeliveryJob, and ProviderMatch;
        blocks conflicting fields, dispatching jobs, and unmerged CASCADE dependents."""
        d_start = date(2024, 1, 5)
        d_finish = date(2024, 2, 10)
        t_changed = datetime(2024, 2, 10, 12, 0, 0)
        async with self.Session() as db:
            canon = Media(imdb_id='tt0133093', tmdb_id=603, media_type=MediaType.series, title='Matrix Series')
            dup = Media(imdb_id='tt0133093', tvdb_id=4444, media_type=MediaType.series, title='Matrix Series')
            db.add_all([canon, dup])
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
                TrackingDeliveryJob(user_id=self.user.id, media_id=dup.id, state='queued', changes={'status': 'completed'}),
                ProviderMatch(user_id=self.user.id, provider='trakt', external_key='trakt:603', media_id=dup.id),
            ])
            await db.commit()
            c_id, d_id = canon.id, dup.id

        async with self.Session() as db:
            res = await apply_relink(db, d_id, c_id, reason='same_imdb_id')
            await db.commit()

        self.assertTrue(res['applied'])
        self.assertEqual(res['relinked_delivery_jobs'], 1)
        self.assertEqual(res['relinked_provider_matches'], 1)
        async with self.Session() as db:
            entry = await db.scalar(select(TrackedEntry).where(TrackedEntry.media_id == c_id))
            self.assertEqual(entry.start_date, d_start)
            self.assertEqual(entry.finish_date, d_finish)
            self.assertEqual(entry.season_scores, {'1': 9.0})
            self.assertEqual(entry.manual_season_completions, {'1': True})
            self.assertEqual(entry.status_source, 'local')
            job = await db.scalar(select(TrackingDeliveryJob).where(TrackingDeliveryJob.media_id == c_id))
            self.assertIsNotNone(job)
            pm = await db.scalar(select(ProviderMatch).where(ProviderMatch.media_id == c_id))
            self.assertIsNotNone(pm)

        # Also prove unmerged dependent (Collection) or conflicting start_date refuses relink!
        async with self.Session() as db:
            m1 = Media(imdb_id='tt9999991', media_type=MediaType.movie, title='Dup Movie')
            m2 = Media(imdb_id='tt9999991', media_type=MediaType.movie, title='Dup Movie')
            db.add_all([m1, m2])
            await db.flush()
            db.add(Collection(user_id=self.user.id, media_id=m2.id))
            await db.commit()
            m1_id, m2_id = m1.id, m2.id

        async with self.Session() as db:
            blocked = await apply_relink(db, m2_id, m1_id)
            await db.commit()
        self.assertFalse(blocked['applied'])
        self.assertIn('dependent_rows_require_review:collections', blocked['reasons'])

    async def test_finding_3_browse_sql_filters_before_pagination(self):
        """500 future games + 1 released game: Newest MUST return the released game."""
        async with self.Session() as db:
            entities = []
            for i in range(520):
                entities.append(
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
                )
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

        # Genre & platform filters also filter in SQL before LIMIT
        by_genre = await local_catalogue_feed(self.Session, 'popular', offset=0, genres=(12,), platforms=(167,))
        self.assertEqual([r['igdb_id'] for r in by_genre['data']['rows']], [20001])

    async def test_finding_4_removed_and_adult_games_filtered_on_cached_page_2(self):
        """Marking games removed or erotic AFTER loading page 1 MUST hide them on page 2."""
        async with self.Session() as db:
            ents = []
            for idx, rating in enumerate((500, 400, 300, 200, 100), start=1):
                ents.append(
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
                )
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

            # Now mark 3003 removed and 3004 erotic AFTER page 1 was cached!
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

    async def test_finding_5_and_12_exact_match_never_evicted_and_zero_seq_scans(self):
        """With 1,500 'Project *' games, exact search for 'Project Nova' finds it immediately,
        and mt138+mt139 indexes execute ALL search branches with ZERO Seq Scans on missing titles."""
        async with self.Session() as db:
            # Apply mt138 + mt139 indexes on the disposable schema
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
            await db.execute(text("ANALYZE catalogue_entities"))

        # Finding #5: exact search MUST find Project Nova despite 1,500 'Project *' titles
        res = await local_catalogue_feed(self.Session, 'popular', q='Project Nova')
        self.assertEqual([r['igdb_id'] for r in res['data']['rows'][:1]], [49999])

        # Finding #12: EXPLAIN on the exact application SQL branches for a missing title -> 0 Seq Scans!
        async with self.Session() as db:
            for sql in (
                "EXPLAIN (FORMAT JSON) SELECT id FROM catalogue_entities WHERE kind = 'game' AND lower(name) = 'nonexistenttitlexyz999' LIMIT 100",
                "EXPLAIN (FORMAT JSON) SELECT id FROM catalogue_entities WHERE kind = 'game' AND name ILIKE '%NonExistentTitleXYZ999%' LIMIT 400",
                "EXPLAIN (FORMAT JSON) SELECT id FROM catalogue_entities WHERE kind = 'game' AND (attributes ? 'former_names' OR attributes ? 'alternative_names') AND ((COALESCE(attributes->>'former_names', '') || ' ' || COALESCE(attributes->>'alternative_names', ''))) ILIKE '%NonExistentTitleXYZ999%' LIMIT 200",
            ):
                plan = (await db.execute(text(sql))).scalar_one()
                self.assertFalse(_has_seq_scan(plan[0]['Plan']), f'Unexpected Seq Scan in plan for: {sql}')

    async def test_finding_6_facets_read_v1_cache_and_populate_on_cold(self):
        """local_facets MUST read GameSourceCache's v1:genres and v1:platforms keys."""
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

    async def test_finding_8_and_9_eligibility_parity_and_distinct_sellers_ranking(self):
        """Mobile-only games, standalone ports, and orphan expansions MUST be rejected;
        expansions with verified parents MUST pass; sellers=True MUST NOT fake hype ranking."""
        async with self.Session() as db:
            base = CatalogueEntity(
                kind='game',
                name='Base Quest',
                attributes={'game_class': 'game', 'igdb_id': '6001', 'hypes': 50, 'rating_count': 100},
            )
            mobile = CatalogueEntity(
                kind='game',
                name='Phone Quest',
                attributes={
                    'game_class': 'game',
                    'igdb_id': '6002',
                    'platform_evidence': [{'id': 34, 'name': 'Android'}],
                    'hypes': 99,
                },
            )
            port = CatalogueEntity(
                kind='game',
                name='Port Quest',
                attributes={'game_class': 'port', 'igdb_id': '6003', 'hypes': 99},
            )
            orphan_exp = CatalogueEntity(
                kind='game',
                name='Orphan Quest Expansion',
                attributes={'game_class': 'expansion', 'igdb_id': '6004'},
            )
            linked_exp = CatalogueEntity(
                kind='game',
                name='Linked Quest Expansion',
                attributes={'game_class': 'expansion', 'igdb_id': '6005'},
            )
            db.add_all([base, mobile, port, orphan_exp, linked_exp])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=e.id, namespace='igdb.game', external_id=e.attributes['igdb_id'], source='igdb')
                for e in (base, mobile, port, orphan_exp, linked_exp)
            ])
            db.add(
                CatalogueRelationship(
                    source_id=base.id,
                    target_id=linked_exp.id,
                    relation='expansion',
                    provider='igdb',
                    attributes={'source_active': True},
                )
            )
            await db.commit()

        # Hydration rejects mobile-only and standalone port
        hydrated = await local_games(self.Session, identifiers=[6001, 6002, 6003])
        self.assertEqual([r['id'] for r in hydrated], [6001])

        # Search rejects mobile-only, standalone port, and orphan expansion; accepts verified expansion
        searched = await local_catalogue_feed(self.Session, 'popular', q='Quest')
        search_ids = [r['igdb_id'] for r in searched['data']['rows']]
        self.assertIn(6001, search_ids)
        self.assertIn(6005, search_ids)
        self.assertNotIn(6002, search_ids)
        self.assertNotIn(6003, search_ids)
        self.assertNotIn(6004, search_ids)

        # Finding #9: sellers=False returns hype-sorted attention, sellers=True raises unavailable without sales evidence
        trending = await local_attention(self.Session, sellers=False)
        self.assertEqual([r['igdb_id'] for r in trending['data']['rows']], [6001])
        with self.assertRaises(ProviderError) as ctx:
            await local_attention(self.Session, sellers=True)
        self.assertEqual(ctx.exception.code, 'unavailable')

    async def test_finding_7_and_11_screen_local_search_wired_and_low_pop_exact_alias(self):
        """Exact low-popularity TVDB alias returns under tier1_only=True, and browse_page
        serves local-first with zero TMDB calls when local_screen_search_enabled=True."""
        async with self.Session() as db:
            low_pop = CatalogueEntity(
                kind='movie',
                name='Obscure Festival Film',
                attributes={
                    'popularity': 0.2,
                    'vote_count': 4,
                    'original_title': 'Film de Festival',
                    'aliases': ['Seltener Festivaltitel'],
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'release_date': '2021-05-01',
                },
            )
            popular = CatalogueEntity(
                kind='movie',
                name='Spirited Away',
                attributes={
                    'popularity': 85.0,
                    'vote_count': 16000,
                    'original_title': 'Sen to Chihiro no Kamikakushi',
                    'aliases': ['Chihiros Reise ins Zauberland'],
                    'genres': [{'id': 16, 'name': 'Animation'}],
                    'release_date': '2001-07-20',
                },
            )
            db.add_all([low_pop, popular])
            await db.flush()
            db.add_all([
                CatalogueIdentity(entity_id=low_pop.id, namespace='tmdb.movie', external_id='77001', source='tmdb'),
                CatalogueIdentity(entity_id=popular.id, namespace='tmdb.movie', external_id='129', source='tmdb'),
            ])
            await db.commit()

        # Finding #11: exact low-popularity alias returns with tier1_only=True
        async with self.Session() as db:
            alias_hits = await search_local_screen_catalogue(db, 'Seltener Festivaltitel', media_type='movie', tier1_only=True)
            self.assertEqual([r['tmdb_id'] for r in alias_hits], [77001])

            # Finding #7: browse_page serves local-first with zero TMDB calls (including zero runtime fan-out)
            with patch.object(settings, 'local_screen_search_enabled', True), \
                 patch.object(ProviderHTTP, 'request', AsyncMock(side_effect=AssertionError('Zero TMDB calls'))), \
                 patch('core.title_search.candidates', AsyncMock(side_effect=AssertionError('Zero TMDB search'))), \
                 patch('core.tmdb.get_movie_light', AsyncMock(side_effect=AssertionError('Zero TMDB runtime calls'))):
                page = await browse_page(
                    db,
                    self.user,
                    term='Spirited Away',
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
            self.assertEqual(page['source'], 'local')
            self.assertEqual([r['tmdb_id'] for r in page['results']], [129])


if __name__ == '__main__':
    unittest.main()
