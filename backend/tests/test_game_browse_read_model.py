import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'browse-read-model-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')
from datetime import datetime, timedelta, timezone

from core.game_browse_read_model import (
    CATEGORY_ORDER,
    PREPARED_CATEGORIES,
    _dedupe_rows,
    due,
    page_variant,
    retained_generations,
)
from core.game_browse import (
    GameBrowse,
    decode_prepared_cursor,
    encode_prepared_cursor,
    filters,
    prepared_page,
    prepared_sections,
    project,
)


class GameBrowseReadModelTests(unittest.TestCase):
    def test_prepared_categories_are_the_public_ranked_feeds(self):
        self.assertEqual(PREPARED_CATEGORIES, {
            'trending', 'sellers', 'most_played', 'newest', 'popular', 'score',
        })
        self.assertEqual(set(CATEGORY_ORDER), PREPARED_CATEGORIES)

    def test_due_uses_publication_time_and_keeps_fresh_documents_out(self):
        now = datetime.now(timezone.utc)
        fresh = {'published_at': (now - timedelta(hours=5, minutes=59)).isoformat()}
        old = {'published_at': (now - timedelta(hours=6, seconds=1)).isoformat()}
        self.assertFalse(due(fresh, now.timestamp()))
        self.assertTrue(due(old, now.timestamp()))

    def test_malformed_or_missing_publication_is_due(self):
        self.assertTrue(due(None, 0))
        self.assertTrue(due({}, 0))
        self.assertTrue(due({'published_at': 'invalid'}, 0))

    def test_generation_page_keys_retain_only_current_and_previous(self):
        self.assertEqual(page_variant('new', 96), 'g:new:page:96')
        self.assertEqual(retained_generations('new', 'old'), {'new', 'old'})
        self.assertEqual(retained_generations('new', None), {'new'})

    def test_dedupe_rows_removes_duplicate_igdb_and_canonical_ids(self):
        rows = [
            {'igdb_id': 1942, 'canonical_id': 77, 'title': 'The Witcher 3: Wild Hunt'},
            {'igdb_id': 22439, 'canonical_id': 77, 'title': 'The Witcher 3: Wild Hunt'},
            {'igdb_id': 1942, 'canonical_id': 77, 'title': 'The Witcher 3: Wild Hunt'},
            {'igdb_id': 1020, 'canonical_id': 88, 'title': 'Grand Theft Auto V'},
        ]
        self.assertEqual([r['igdb_id'] for r in _dedupe_rows(rows)], [1942, 1020])

    def test_filters_skip_facets_lookup_when_no_genre_or_platform_selected(self):
        class FailingSources:
            async def facets(self):
                raise AssertionError('facets should not be queried for unfiltered requests')

        query = asyncio.run(filters(FailingSources(), category='trending'))
        self.assertEqual(query['category'], 'trending')
        self.assertEqual(query['genres'], [])
        self.assertEqual(query['platforms'], [])

    def test_newest_default_applies_released_cutoff_for_prepared_pages(self):
        query = asyncio.run(filters(type('Sources', (), {})(), category='newest', today='2026-12-30'))
        self.assertEqual(query['end'], '2026-12-30')
        self.assertEqual(query['released_before'], '2026-12-30')

    def test_preparer_newest_query_applies_released_cutoff_and_default_policy(self):
        from core.game_browse_preparer import _query
        query = _query('newest')
        self.assertIsNotNone(query['end'])
        self.assertEqual(query['released_before'], query['end'])
        self.assertIn('policy', query)
        self.assertGreater(query['policy'].get('ratings', 0), 0)
        self.assertGreater(query['policy'].get('follows', 0), 0)

    def test_prepared_cursor_round_trips_and_distinguishes_prefix(self):
        scope = 'a' * 64
        gen = '0123456789abcdef' * 2
        expires = int(datetime.now(timezone.utc).timestamp()) + 3600
        cursor = encode_prepared_cursor(scope, gen, 24, expires)
        self.assertEqual(decode_prepared_cursor(cursor, scope), (gen, 24, expires))

    def test_prepared_page_reads_manifest_once_and_paginates(self):
        gen = 'abcdef0123456789' * 2
        sample_rows = [
            {'igdb_id': idx, 'canonical_id': 100 + idx, 'title': f'Game {idx}', 'rating_count': 100, 'mobile_only': False}
            for idx in range(1, 35)
        ]
        # Duplicate canonical_id should be filtered out cleanly.
        sample_rows.insert(1, {'igdb_id': 9999, 'canonical_id': 101, 'title': 'Game 1', 'rating_count': 100, 'mobile_only': False})
        doc = {
            'generation': gen,
            'count': len(sample_rows),
            'rows': sample_rows,
            'source': 'prepared Games trending',
            'source_at': None,
            'published_at': datetime.now(timezone.utc).isoformat(),
            'partial': False,
        }
        reader = AsyncMock(return_value=doc)
        query = {
            'category': 'trending', 'genres': [], 'platforms': [], 'start': None,
            'end': None, 'q': '', 'min_metacritic': 0, 'min_igdb_score': 0,
            'timeline': False, 'hide_erotic_games': True,
        }
        with patch('core.game_browse_read_model.read_page_document', reader):
            first = asyncio.run(prepared_page(object(), query, limit=24))
            self.assertEqual(reader.await_count, 1)
            self.assertEqual(len(first['rows']), 24)
            self.assertEqual(first['rows'][0]['igdb_id'], 1)
            self.assertEqual(first['rows'][1]['igdb_id'], 2)
            self.assertTrue(first['has_more'])
            self.assertIsNotNone(first['cursor'])

            second = asyncio.run(prepared_page(object(), query, limit=24, cursor=first['cursor']))
            self.assertEqual(reader.await_count, 2)
            self.assertEqual(len(second['rows']), 10)
            self.assertFalse(second['has_more'])
            self.assertIsNone(second['cursor'])

    def test_project_deduplicates_cards_resolving_to_same_canonical_entity(self):
        class FakeResult:
            def __init__(self, rows):
                self._rows = rows

            def all(self):
                return self._rows

        class FakeDB:
            async def execute(self, _query):
                # Two distinct IGDB IDs both linked to CatalogueEntity 77 (e.g. Witcher 3)
                return FakeResult([
                    ('1942', 77, 'completed', 9.0, None, None),
                    ('22439', 77, 'completed', 9.0, None, None),
                    ('1020', 88, 'completed', 10.0, None, None),
                ])

        page = {
            'rows': [
                {'igdb_id': 1020, 'title': 'Grand Theft Auto V', 'game_class': 'game'},
                {'igdb_id': 1942, 'title': 'The Witcher 3: Wild Hunt', 'game_class': 'game'},
                {'igdb_id': 22439, 'title': 'The Witcher 3: Wild Hunt', 'game_class': 'game'},
            ],
            'has_more': False,
        }
        projected = asyncio.run(project(FakeDB(), 1, page))
        self.assertEqual([c['title'] for c in projected['results']], [
            'Grand Theft Auto V',
            'The Witcher 3: Wild Hunt',
        ])
        self.assertEqual([c['id'] for c in projected['results']], [88, 77])

    def test_prepared_sections_loads_all_shelves_in_one_read_and_one_projection(self):
        sections_payload = {
            'published_at': datetime.now(timezone.utc).isoformat(),
            'sections': {
                cat: {
                    'rows': [{'igdb_id': idx * 10 + i, 'title': f'{cat} {i}', 'rating_count': 100, 'mobile_only': False}
                             for i in range(8)],
                    'count': 100,
                    'source': f'prepared {cat}',
                    'source_at': None,
                    'published_at': datetime.now(timezone.utc).isoformat(),
                    'partial': False,
                }
                for idx, cat in enumerate(CATEGORY_ORDER, start=1)
            },
        }
        read_sections_mock = AsyncMock(return_value=sections_payload)

        class FakeResult:
            def all(self):
                return []

        class CountingDB:
            def __init__(self):
                self.queries = 0

            async def execute(self, _query):
                self.queries += 1
                return FakeResult()

        db = CountingDB()
        with patch('core.game_browse_read_model.read_sections', read_sections_mock), \
                patch('core.local_authority.is_local', return_value=False):
            result = asyncio.run(prepared_sections(db, None, approved=False, saved={}))
        self.assertEqual(read_sections_mock.await_count, 1)
        self.assertEqual(db.queries, 1)
        self.assertEqual(len(result['sections']), len(CATEGORY_ORDER))
        for shelf in result['sections']:
            self.assertIsNotNone(shelf['payload'])
            self.assertEqual(len(shelf['payload']['results']), 6)

    def test_non_prepared_page_still_loads_its_provider_frame(self):
        class Cache:
            async def get(self, provider, kind, key, loader, **kwargs):
                return {'data': await loader(), 'stale': False}

        service = GameBrowse(type('Sources', (), {'cache': Cache()})())
        service.frame = AsyncMock(return_value={'data': {
            'rows': [{'igdb_id': 1, 'title': 'Remote'}], 'has_more': False,
            'source': 'fixture', 'source_at': None,
        }})
        query = {'category': 'trending', 'genres': [], 'platforms': [], 'start': None,
                 'end': None, 'q': '', 'min_metacritic': 0, 'min_igdb_score': 0,
                 'timeline': False, 'hide_erotic_games': True}
        result = asyncio.run(service.page(query, limit=1))
        self.assertEqual([row['igdb_id'] for row in result['rows']], [1])

    def test_prepared_page_picks_up_in_place_extension_on_same_generation(self):
        gen = '1122334455667788' * 2
        page0_rows = [
            {'igdb_id': idx, 'canonical_id': 1000 + idx, 'title': f'Game {idx}', 'rating_count': 100, 'mobile_only': False}
            for idx in range(1, 49)
        ]
        page1_rows = [
            {'igdb_id': idx, 'canonical_id': 1000 + idx, 'title': f'Game {idx}', 'rating_count': 100, 'mobile_only': False}
            for idx in range(49, 73)
        ]
        # Page 0 doc still has the old count (48), while manifest has extended to 72 on the same generation.
        old_page0_doc = {
            'generation': gen, 'count': 48, 'rows': page0_rows,
            'source': 'prepared Games score', 'source_at': None,
            'published_at': datetime.now(timezone.utc).isoformat(),
            'partial': True, 'pages_prepared': 1, 'exhausted': False,
        }
        extended_page1_doc = {
            'generation': gen, 'count': 72, 'rows': page1_rows,
            'source': 'prepared Games score', 'source_at': None,
            'published_at': datetime.now(timezone.utc).isoformat(),
            'partial': True, 'pages_prepared': 2, 'exhausted': False,
        }
        extended_manifest = {
            'generation': gen, 'count': 72, 'rows': page0_rows,
            'source': 'prepared Games score', 'source_at': None,
            'published_at': datetime.now(timezone.utc).isoformat(),
            'partial': True, 'pages_prepared': 2, 'exhausted': False,
        }

        async def fake_read_page_doc(_db, _cat, offset, _gen=None):
            if offset == 0:
                return old_page0_doc
            if offset == 48:
                return extended_page1_doc
            return None

        query = {
            'category': 'score', 'genres': [], 'platforms': [], 'start': None,
            'end': None, 'q': '', 'min_metacritic': 0, 'min_igdb_score': 0,
            'timeline': False, 'hide_erotic_games': True,
        }
        with patch('core.game_browse_read_model.read_page_document', side_effect=fake_read_page_doc), \
                patch('core.game_browse_read_model.read_manifest', AsyncMock(return_value=extended_manifest)):
            first = asyncio.run(prepared_page(object(), query, limit=24))
            self.assertEqual(len(first['rows']), 24)
            self.assertTrue(first['has_more'])
            self.assertTrue(first['prepare_more'])
            second = asyncio.run(prepared_page(object(), query, limit=24, cursor=first['cursor']))
            self.assertEqual(len(second['rows']), 24)
            self.assertTrue(second['has_more'])
            third = asyncio.run(prepared_page(object(), query, limit=24, cursor=second['cursor']))
            self.assertEqual(len(third['rows']), 24)
            self.assertEqual(third['rows'][0]['igdb_id'], 49)
            self.assertFalse(third['has_more'])
            self.assertTrue(third['can_extend'])

    def test_schedule_extension_caps_at_100_pages_and_coalesces(self):
        from core import game_browse_preparer

        async def run():
            game_browse_preparer._extension_tasks.clear()
            game_browse_preparer._extension_cooldowns.clear()
            self.assertEqual(game_browse_preparer.MAX_EXTENDED_PAGES, 100)
            self.assertIsNone(game_browse_preparer.schedule_extension('score', 4800, pages_prepared=100, exhausted=False))
            self.assertIsNone(game_browse_preparer.schedule_extension('score', 240, pages_prepared=5, exhausted=True))

            started = asyncio.Event()
            release = asyncio.Event()
            calls = []

            async def fake_extend(category, target_pages):
                calls.append((category, target_pages))
                started.set()
                await release.wait()
                return target_pages * 48

            with patch('core.game_browse_preparer.extend', side_effect=fake_extend):
                task1 = game_browse_preparer.schedule_extension('score', 240, pages_prepared=5, exhausted=False)
                self.assertIsNotNone(task1)
                await started.wait()
                task2 = game_browse_preparer.schedule_extension('score', 240, pages_prepared=5, exhausted=False)
                self.assertIs(task1, task2)
                release.set()
                await task1
            # 5 pages < CATEGORY_MAX_PAGES['score'] (20), so it upgrades straight to 20 pages.
            self.assertEqual(calls, [('score', 20)])

        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
