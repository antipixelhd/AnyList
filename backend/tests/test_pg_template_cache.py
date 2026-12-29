"""Unit tests for the disposable PostgreSQL template-database cache."""
import unittest

import pg_template_cache


class PgTemplateCacheTests(unittest.TestCase):
    def test_swap_database_preserves_scheme_credentials_and_query(self):
        url = "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/anylist_test_w0?ssl=disable"
        self.assertEqual(
            pg_template_cache.swap_database(url, "t_stats_abc123"),
            "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/t_stats_abc123?ssl=disable",
        )

    def test_maintenance_url_strips_asyncpg_driver_and_targets_postgres_db(self):
        url = "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/anylist_test_w0"
        self.assertEqual(
            pg_template_cache._maintenance_url(url),
            "postgresql://anylist:pw@127.0.0.1:5432/postgres",
        )

    def test_safe_slug_bounds_identifier_length(self):
        slug = pg_template_cache._safe_slug("Stats-Contrib/Details!!VeryLongName", max_len=16)
        self.assertLessEqual(len(slug), 16)
        self.assertRegex(slug, r"^[a-z0-9_]+$")


if __name__ == "__main__":
    unittest.main()
