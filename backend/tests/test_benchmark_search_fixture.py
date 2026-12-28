import unittest

from scripts.benchmark_search import fixture_version_key, select_setup_components


class BenchmarkSearchFixtureTests(unittest.TestCase):
    def test_fixture_key_is_stable_and_includes_seed_inputs(self):
        first = fixture_version_key(cases=['game_search'], local_titles=400,
                                    credit_works=80, repository_revision='abc123')
        same = fixture_version_key(cases=['game_search'], local_titles=400,
                                   credit_works=80, repository_revision='abc123')
        changed = fixture_version_key(cases=['game_search'], local_titles=401,
                                      credit_works=80, repository_revision='abc123')
        migrated = fixture_version_key(cases=['game_search'], local_titles=400,
                                       credit_works=80, repository_revision='def456')
        self.assertEqual(first, same)
        self.assertNotEqual(first, changed)
        self.assertNotEqual(first, migrated)

    def test_setup_selection_is_case_aware(self):
        self.assertEqual(select_setup_components(['actor']), ('contributors',))
        self.assertEqual(select_setup_components(['game_search']), ('games',))
        self.assertEqual(select_setup_components(['screen_activity_profile']),
                         ('lists', 'activity'))
        self.assertEqual(select_setup_components(None),
                         ('search', 'contributors', 'games', 'lists', 'activity'))


if __name__ == '__main__':
    unittest.main()
