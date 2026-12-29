import importlib.util
from pathlib import Path
import unittest

SCRIPT = Path(__file__).resolve().with_name("run_media_provider_matrix.py")
SPEC = importlib.util.spec_from_file_location("run_media_provider_matrix", SCRIPT)
mod = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(mod)


class MediaProviderMatrixRunnerTests(unittest.TestCase):
    def test_validate_disposable_database_url_allows_loopback_test_db_only(self):
        valid = "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/anylist_test"
        self.assertEqual(mod.validate_disposable_database_url(valid), valid)
        for bad in (
            "postgresql+asyncpg://anylist:pw@db.internal:5432/anylist_test",
            "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/anylist_prod",
            "sqlite+aiosqlite:///tmp/anylist_test.db",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                mod.validate_disposable_database_url(bad)

    def test_partition_test_ids_balances_heavy_tests_without_loss(self):
        ids = [
            f"test_media_provider_matrix.ProviderReadback.test_{i}" for i in range(6)
        ] + [
            f"test_steam_wishlist_pg.WishlistDatabaseTests.test_{i}" for i in range(4)
        ] + [
            f"test_trakt.TraktTests.test_{i}" for i in range(8)
        ]
        buckets = mod.partition_test_ids(ids, 4)
        self.assertEqual(len(buckets), 4)
        flattened = [item for bucket in buckets for item in bucket]
        self.assertEqual(sorted(flattened), sorted(ids))
        # Each worker should receive at least one heavy test rather than clumping.
        for bucket in buckets:
            self.assertTrue(
                any(
                    t.startswith(("test_media_provider_matrix.", "test_steam_wishlist_pg."))
                    for t in bucket
                )
            )

    def test_merge_worker_reports_combines_counts_and_scenarios(self):
        merged = mod.merge_worker_reports(
            [
                {
                    "tests_run": 10,
                    "failures": [],
                    "errors": [],
                    "skipped": [],
                    "completed_scenarios": ["b"],
                    "unverified": [],
                    "capabilities": ["x"],
                    "successful": True,
                },
                {
                    "tests_run": 12,
                    "failures": [],
                    "errors": [],
                    "skipped": [],
                    "completed_scenarios": ["a"],
                    "unverified": [],
                    "capabilities": ["y"],
                    "successful": True,
                },
            ]
        )
        self.assertEqual(merged["tests_run"], 22)
        self.assertEqual(merged["completed_scenarios"], ["a", "b"])
        self.assertEqual(merged["capabilities"], ["x", "y"])
        self.assertTrue(merged["successful"])


if __name__ == "__main__":
    unittest.main()
