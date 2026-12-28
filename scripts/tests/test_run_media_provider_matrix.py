import importlib.util
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).parents[1] / "run_media_provider_matrix.py"
spec = importlib.util.spec_from_file_location("provider_matrix_runner", MODULE_PATH)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class ProviderMatrixHelpersTests(unittest.TestCase):
    def test_reuse_requires_loopback_test_database(self):
        self.assertEqual(
            runner.validate_disposable_database_url(
                "postgresql+asyncpg://postgres:pw@127.0.0.1:55439/anylist_test"
            ),
            "postgresql+asyncpg://postgres:pw@127.0.0.1:55439/anylist_test",
        )
        for url in (
            "postgresql://db.example/anylist_test",
            "postgresql://127.0.0.1/anylist",
            "https://127.0.0.1/anylist_test",
        ):
            with self.assertRaises(ValueError):
                runner.validate_disposable_database_url(url)

    def test_partition_is_bounded_and_stable(self):
        groups = runner.partition_provider_groups(["plex", "nuvio", "plex", "steam", "trakt"], 2)
        self.assertEqual(groups, [["plex", "steam"], ["nuvio", "trakt"]])
        self.assertLessEqual(len(groups), 2)


if __name__ == "__main__":
    unittest.main()
