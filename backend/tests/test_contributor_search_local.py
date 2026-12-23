import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core import contributor_search


class LocalContributorSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.viewer = SimpleNamespace(id=7, games_access=False, is_admin=False)

    async def test_local_miss_does_not_fall_back_to_tmdb(self):
        empty = {'results': {'actor': [], 'staff': [], 'studio': []},
                 'partial': False, 'unavailable': False,
                 'verification_pending': False,
                 'section_pending': {'actor': False, 'staff': False, 'studio': False}}
        with patch.object(contributor_search.app_settings, 'local_contributor_search_enabled', True), \
             patch('core.local_contributor_search.local_results', new=AsyncMock(return_value=None)), \
             patch.object(contributor_search, 'provider_results', new=AsyncMock()) as provider, \
             patch.object(contributor_search.tmdb, 'search_people', new=AsyncMock()) as people, \
             patch.object(contributor_search.tmdb, 'search_company', new=AsyncMock()) as companies:
            result = await contributor_search.search_contributors(
                None, self.viewer, 'Cyberpunk', 'people', 'movies_series', expand=True)

        self.assertEqual(result, empty)
        provider.assert_not_awaited()
        people.assert_not_awaited()
        companies.assert_not_awaited()

    async def test_local_hit_is_returned_without_tmdb_discovery(self):
        local = {'results': {'actor': [{'key': 'catalogue:11', 'name': 'Cyberpunk'}],
                             'staff': [], 'studio': []},
                 'partial': False, 'unavailable': False,
                 'verification_pending': False,
                 'section_pending': {'actor': False, 'staff': False, 'studio': False}}
        with patch.object(contributor_search.app_settings, 'local_contributor_search_enabled', True), \
             patch('core.local_contributor_search.local_results', new=AsyncMock(return_value=local)), \
             patch.object(contributor_search, 'provider_results', new=AsyncMock()) as provider, \
             patch.object(contributor_search.tmdb, 'search_people', new=AsyncMock()) as people, \
             patch.object(contributor_search.tmdb, 'search_company', new=AsyncMock()) as companies:
            result = await contributor_search.search_contributors(
                None, self.viewer, 'Cyberpunk', 'actor', 'movies_series')

        self.assertIs(result, local)
        provider.assert_not_awaited()
        people.assert_not_awaited()
        companies.assert_not_awaited()

    async def test_expanded_discovery_uses_local_candidates_only(self):
        groups = {'actor': [{'key': 'catalogue:11'}], 'staff': [], 'studio': []}
        with patch.object(contributor_search.app_settings, 'local_contributor_search_enabled', True), \
             patch.object(contributor_search, 'local_matches', new=AsyncMock(return_value=groups)), \
             patch.object(contributor_search.tmdb, 'search_people', new=AsyncMock()) as people, \
             patch.object(contributor_search.tmdb, 'search_company', new=AsyncMock()) as companies:
            result, failed = await contributor_search._discover_candidates(
                None, self.viewer, 'Cyberpunk', 'actor', 'tmdb-key')

        self.assertEqual(result, groups)
        self.assertFalse(failed)
        people.assert_not_awaited()
        companies.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
