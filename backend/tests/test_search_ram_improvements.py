import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'search-ram-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost:5432/test')

class TestSearchRamImprovements(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_browse_cache_keeps_editor_state_per_viewer(self):
        from core import browse, local_search_ram

        cached = {
            'results': [{'id': 42, 'tmdb_id': 4242, 'type': 'movie', 'title': 'Star'}],
            'page': 1, 'cursor': None, 'has_more': False, 'source': 'local',
            'notice': None, 'partial': False,
        }
        db = SimpleNamespace(scalars=AsyncMock(return_value=[]))
        missing_search = AsyncMock()

        async def attach(_db, viewer, results, _media, *, membership_current):
            results[0]['entry'] = {'viewer': viewer.id}
            return False

        args = dict(
            term='star', media_type='movie', page=1, filters={'sort': 'title'},
            show_anime=True, mdblist_key=None, keyset_bound=None, scope_digest='scope',
            attach_context=True, context_media=None, membership_current=False,
            show_season=False, season_context_size=0,
        )
        with patch.object(local_search_ram, 'enabled', return_value=True), \
             patch.object(local_search_ram, 'make_key', return_value=('cache',)), \
             patch.object(local_search_ram, 'get', return_value=cached), \
             patch.object(browse, 'attach_browse_editor', side_effect=attach), \
             patch('core.screen_local_search.local_screen_candidates', missing_search), \
             patch.object(browse, 'fetch_local_rows', missing_search), \
             patch('core.screen_local_search.authoritative_catalogue_visibility', missing_search):
            first = await browse._unified_local_screen_search(db, SimpleNamespace(id=1), **args)
            second = await browse._unified_local_screen_search(db, SimpleNamespace(id=2), **args)

        self.assertEqual(first['results'][0]['entry'], {'viewer': 1})
        self.assertEqual(second['results'][0]['entry'], {'viewer': 2})
        self.assertNotIn('entry', cached['results'][0])
        missing_search.assert_not_awaited()
        self.assertEqual(db.scalars.await_count, 2)




    async def test_local_igdb_discovery_skips_remote_slots(self):
        from core import game_discovery

        local_rows = [{'external_id': '7', 'name': 'Fixture', 'image_url': None,
                       'release_date': None, 'game_class': 'game', 'is_erotic': False}]
        mapped = {'results': [{'igdb_id': 7}]}
        with patch('core.local_authority.is_local', return_value=True), \
             patch('core.game_local_browse.local_search', AsyncMock(return_value=local_rows)) as local, \
             patch.object(game_discovery, 'candidates', AsyncMock()) as remote, \
             patch.object(game_discovery, 'mapped_results', AsyncMock(return_value=mapped)) as project:
            result = await game_discovery.search(SimpleNamespace(), 'fixture')
        self.assertEqual(result, mapped)
        local.assert_awaited_once()
        remote.assert_not_awaited()
        project.assert_awaited_once()

    async def test_ranked_game_preview_cache_avoids_expansion_and_steam_sql(self):
        from core import game_local_browse, local_search_ram

        row = SimpleNamespace(id=9, attributes={'game_class': 'expansion'})
        cards = [{'igdb_id': 9, 'title': 'Fixture'}]
        with patch.object(local_search_ram, 'make_key', return_value=('preview',)), \
             patch.object(local_search_ram, 'get', return_value=cards), \
             patch.object(game_local_browse, '_verified_expansion_entity_ids', AsyncMock()) as verify, \
             patch.object(game_local_browse, 'rank_text_matches', AsyncMock()) as rank:
            result = await game_local_browse.ranked_preview_cards(SimpleNamespace(), 'fixture', [row])
        self.assertEqual(result, cards)
        verify.assert_not_awaited()
        rank.assert_not_awaited()

    async def test_local_results_reuses_supplied_policy(self):
        from core import local_contributor_search

        policy = {
            'show_anime': True,
            'filters': {'min_runtime': 30, 'excluded_genres': []},
            'studio_filters': {'min_runtime': 30, 'excluded_genres': [], 'min_popularity': 14},
        }
        with patch.object(local_contributor_search, 'verification_policy', AsyncMock()) as read, \
             patch.object(local_contributor_search, 'indexed_names', AsyncMock(return_value=[])):
            result = await local_contributor_search.local_results(
                SimpleNamespace(), SimpleNamespace(id=1), 'star', 'all',
                'movies_series', True, preview=True, policy=policy,
            )
        self.assertIsNone(result)
        read.assert_not_awaited()

    async def test_quick_local_all_forwards_loaded_policy(self):
        from core import quick_local

        policy = {
            'show_anime': True,
            'filters': {'min_runtime': 30, 'excluded_genres': []},
        }
        title = SimpleNamespace(kind='movie', native='7')
        with patch.object(quick_local.settings, 'local_screen_search_enabled', True), \
             patch.object(quick_local.settings, 'local_contributor_search_enabled', True), \
             patch.object(quick_local, 'title_candidates', AsyncMock(return_value=[title])), \
             patch.object(quick_local, 'visibility', AsyncMock(return_value=(policy, {}, False))), \
             patch.object(quick_local, 'screen_cards', return_value=[]), \
             patch.object(quick_local, 'local_results', AsyncMock(return_value=None)) as results:
            await quick_local.suggestions(
                SimpleNamespace(), SimpleNamespace(id=1), 'star', True, False, 'all'
            )
        results.assert_awaited_once()
        self.assertIs(results.await_args.kwargs['policy'], policy)


if __name__ == '__main__':
    unittest.main()
