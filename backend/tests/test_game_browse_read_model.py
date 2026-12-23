import asyncio
import os
import unittest
from unittest.mock import AsyncMock

os.environ.setdefault('SECRET_KEY', 'browse-read-model-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')
from datetime import datetime, timedelta, timezone

from core.game_browse_read_model import PREPARED_CATEGORIES, due
from core.game_browse import GameBrowse


class GameBrowseReadModelTests(unittest.TestCase):
    def test_prepared_categories_are_the_public_ranked_feeds(self):
        self.assertEqual(PREPARED_CATEGORIES, {
            'trending', 'sellers', 'most_played', 'newest', 'popular', 'score',
        })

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


if __name__ == '__main__':
    unittest.main()
