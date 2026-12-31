import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import generation


class FakeDB:
    def __init__(self, rows):
        self.rows = rows

    async def scalars(self, _query):
        return self.rows


class ScopeGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_only_wikidata_is_rejected(self):
        row = SimpleNamespace(
            source="wikidata", active=True,
            coverage={"scope": "retrieved_game_evidence", "complete": True},
            published_at=SimpleNamespace(), observed_at=SimpleNamespace(), id="partial",
        )
        with self.assertRaises(generation.IncompleteWikidataScope):
            await generation.active(FakeDB([row]))

    async def test_complete_scopes_are_allowed(self):
        rows = [
            SimpleNamespace(source="imdb", active=True, coverage={"complete": True},
                            published_at=generation.m.now(), observed_at=generation.m.now(), id="imdb"),
            SimpleNamespace(source="wikidata", active=True,
                            coverage={"scope": "complete_wikidata_game_links", "complete": True},
                            published_at=generation.m.now(), observed_at=generation.m.now(), id="wiki"),
        ]
        result = await generation.active(FakeDB(rows))
        self.assertEqual(result, {"imdb": "imdb", "wikidata": "wiki"})


if __name__ == "__main__":
    unittest.main()
