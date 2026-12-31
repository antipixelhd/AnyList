import asyncio
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'browse-deep-paging-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from core.browse_cursor import decode_search_cursor
from core.browse_deep_paging import (
    DeepCursorExpired,
    DeepCursorInvalid,
    decode_deep_cursor,
    deep_scope,
    encode_deep_cursor,
    is_deep_cursor,
    keyset_predicate,
)
from core.game_browse import prepared_page
from core.game_browse_read_model import MAX_EXTENDED_PAGES
from core.game_local_browse import game_keyset_cursor_from_row, game_keyset_scope
from core.screen_local_search import screen_deep_cursor_from_item, screen_deep_scope


class BrowseDeepPagingTests(unittest.TestCase):
    def test_deep_cursor_round_trips_and_enforces_scope_and_expiry(self):
        scope = deep_scope('gk', {'category': 'popular', 'limit': 24})
        other_scope = deep_scope('gk', {'category': 'newest', 'limit': 24})
        cursor = encode_deep_cursor('gk', scope, [120, 45], 9876, ttl_seconds=600, now=1000.0)
        self.assertTrue(is_deep_cursor(cursor, 'gk'))
        self.assertFalse(is_deep_cursor(cursor, 'sk'))
        self.assertLessEqual(len(cursor), 160)

        values, entity_id = decode_deep_cursor(cursor, 'gk', scope, now=1100.0)
        self.assertEqual(values, [120, 45])
        self.assertEqual(entity_id, 9876)

        with self.assertRaises(DeepCursorInvalid):
            decode_deep_cursor(cursor, 'gk', other_scope, now=1100.0)

        with self.assertRaises(DeepCursorExpired):
            decode_deep_cursor(cursor, 'gk', scope, now=1700.0)

    def test_screen_deep_cursor_decodes_via_browse_cursor(self):
        filters = {'genres': [], 'start': None, 'end': None, 'min_score': 0}
        item = {'id': 42, 'popularity': 88.5, 'vote_count': 1200, 'release_date': '2024-05-01', 'title': 'Dune'}
        cursor = screen_deep_cursor_from_item('movie', 'popular', filters, True, 24, item, entity_id=555)
        self.assertIsNotNone(cursor)
        self.assertEqual(decode_search_cursor(cursor), ('screen_deep', cursor))

        scope = screen_deep_scope('movie', 'popular', filters, True, 24)
        values, entity_id = decode_deep_cursor(cursor, 'sk', scope)
        self.assertEqual(values, [88.5, 1200])
        self.assertEqual(entity_id, 555)

    def test_keyset_predicate_builds_mixed_desc_asc_clause(self):
        from models.catalogue import CatalogueEntity
        pred = keyset_predicate([
            (CatalogueEntity.name, 'matrix', 'asc'),
            (CatalogueEntity.id, 123, 'asc'),
        ])
        sql = str(pred)
        self.assertIn('catalogue_entities.name >', sql)
        self.assertIn('catalogue_entities.id >', sql)

    def test_games_prepared_page_hands_off_to_local_keyset_at_100_page_cap(self):
        gen = 'aabbccddeeff0011' * 2
        tail_rows = [
            {
                'igdb_id': 5000 + idx,
                'canonical_id': 9000 + idx,
                'title': f'Game {idx}',
                'rating_count': 200 - idx,
                'hypes': 50,
                'mobile_only': False,
            }
            for idx in range(24)
        ]
        doc = {
            'generation': gen,
            'count': 24,
            'rows': tail_rows,
            'source': 'prepared Games popular',
            'source_at': None,
            'published_at': datetime.now(timezone.utc).isoformat(),
            'partial': True,
            'pages_prepared': MAX_EXTENDED_PAGES,
            'exhausted': True,
        }
        query = {
            'category': 'popular', 'genres': [], 'platforms': [], 'start': None,
            'end': None, 'q': '', 'min_metacritic': 0, 'min_igdb_score': 0,
            'timeline': False, 'hide_erotic_games': True,
        }
        with patch('core.game_browse_read_model.read_page_document', AsyncMock(return_value=doc)), \
                patch('core.local_authority.is_local', return_value=True):
            page = asyncio.run(prepared_page(object(), query, limit=24))
        self.assertTrue(page['has_more'])
        self.assertTrue(is_deep_cursor(page['cursor'], 'gk'))
        expected_scope = game_keyset_scope(query, 24)
        values, entity_id = decode_deep_cursor(page['cursor'], 'gk', expected_scope)
        self.assertEqual(values, [tail_rows[-1]['rating_count'], tail_rows[-1]['hypes']])
        self.assertEqual(entity_id, tail_rows[-1]['canonical_id'])
        self.assertEqual(page['cursor'][:10], game_keyset_cursor_from_row(query, 24, tail_rows[-1])[:10])


if __name__ == '__main__':
    unittest.main()
