import unittest

from catalogue_identity_preflight import namespace_matches_kind


class CatalogueIdentityPreflightTests(unittest.TestCase):
    def test_allows_matching_qualified_kinds(self):
        self.assertTrue(namespace_matches_kind("igdb.game", "game"))
        self.assertTrue(namespace_matches_kind("tmdb.series", "series"))

    def test_rejects_cross_kind_reuse(self):
        self.assertFalse(namespace_matches_kind("igdb.game", "movie"))
        self.assertFalse(namespace_matches_kind("tmdb.movie", "series"))

    def test_unknown_namespace_fails_closed(self):
        self.assertFalse(namespace_matches_kind("provider.unknown", "game"))
