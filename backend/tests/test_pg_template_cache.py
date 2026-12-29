"""Unit and PostgreSQL isolation tests for the disposable template-database cache."""
import os
import unittest
from unittest.mock import patch

import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import pg_template_cache

PG_URL = os.getenv("STATISTICS_TEST_DATABASE_URL") or os.getenv("TRACKING_TEST_DATABASE_URL")


class PgTemplateCacheUnitTests(unittest.TestCase):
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

    def test_validate_disposable_url_rejects_non_disposable_targets(self):
        pg_template_cache._validate_disposable_url(
            "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/anylist_test_w0"
        )
        pg_template_cache._validate_disposable_url(
            "postgresql+asyncpg://anylist:pw@127.0.0.1:55449/catalogue_test"
        )
        for bad in (
            "postgresql+asyncpg://anylist:pw@prod.internal:5432/anylist_test",
            "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/anylist_prod",
            "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/postgres",
        ):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                pg_template_cache._validate_disposable_url(bad)


class PgTemplateCacheAsyncUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_disable_env_var_forces_fallback(self):
        async def should_not_run(_engine, _meta):
            raise AssertionError("builder must not run when disabled")

        with patch.dict(os.environ, {"ANYLIST_TEST_DISABLE_PG_TEMPLATES": "1"}):
            tpl_db, meta = await pg_template_cache.ensure_template(
                "postgresql+asyncpg://anylist:pw@127.0.0.1:5432/anylist_test",
                "disabled_check",
                "statistics_test",
                should_not_run,
            )
        self.assertIsNone(tpl_db)
        self.assertIsNone(meta)


@unittest.skipUnless(PG_URL, "Requires explicit disposable PostgreSQL")
class PgTemplateCachePostgresIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_clones_isolate_dml_and_ddl_and_clean_up_databases(self):
        build_calls = 0

        async def build_base(engine, _meta):
            nonlocal build_calls
            build_calls += 1
            async with engine.begin() as conn:
                await conn.execute(text("CREATE TABLE iso_probe (id INT PRIMARY KEY, label TEXT)"))
                await conn.execute(text("INSERT INTO iso_probe (id, label) VALUES (1, 'seed')"))
            return {"seed_id": 1}

        async def build_child(engine, parent_meta):
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE iso_probe ADD COLUMN extra TEXT DEFAULT 'child'"))
            return {**parent_meta, "child": True}

        base_tpl, base_meta = await pg_template_cache.ensure_template(
            PG_URL, "iso_base", "iso_schema", build_base
        )
        self.assertIsNotNone(base_tpl)
        self.assertEqual(base_meta, {"seed_id": 1})

        # Second ensure_template call must hit the in-process cache without rebuilding.
        base_tpl_2, _ = await pg_template_cache.ensure_template(
            PG_URL, "iso_base", "iso_schema", build_base
        )
        self.assertEqual(base_tpl_2, base_tpl)
        self.assertEqual(build_calls, 1)

        child_tpl, child_meta = await pg_template_cache.ensure_template(
            PG_URL, "iso_child", "iso_schema", build_child, parent_key="iso_base"
        )
        self.assertIsNotNone(child_tpl)
        self.assertEqual(child_meta, {"seed_id": 1, "child": True})

        db_a, url_a = await pg_template_cache.clone_from_template(PG_URL, child_tpl, "iso_a")
        db_b, url_b = await pg_template_cache.clone_from_template(PG_URL, child_tpl, "iso_b")
        try:
            eng_a = create_async_engine(
                url_a, connect_args={"server_settings": {"search_path": "iso_schema,public"}}
            )
            eng_b = create_async_engine(
                url_b, connect_args={"server_settings": {"search_path": "iso_schema,public"}}
            )
            try:
                # Mutate both DML and DDL destructively in clone A.
                async with eng_a.begin() as conn:
                    await conn.execute(text("INSERT INTO iso_probe (id, label) VALUES (2, 'dirty')"))
                    await conn.execute(text("DROP TABLE iso_probe"))

                # Clone B must be completely unaffected and see the exact seeded child schema.
                async with eng_b.begin() as conn:
                    rows = (await conn.execute(text("SELECT id, label, extra FROM iso_probe"))).all()
                    self.assertEqual(rows, [(1, "seed", "child")])
            finally:
                await eng_a.dispose()
                await eng_b.dispose()
        finally:
            await pg_template_cache.drop_cloned_database(PG_URL, db_a)
            await pg_template_cache.drop_cloned_database(PG_URL, db_b)

        # Verify dropped clones no longer exist in pg_database.
        conn = await asyncpg.connect(pg_template_cache._maintenance_url(PG_URL))
        try:
            remaining = await conn.fetch(
                "SELECT datname FROM pg_database WHERE datname = ANY($1::text[])",
                [db_a, db_b],
            )
            self.assertEqual(remaining, [])
        finally:
            await conn.close()


if __name__ == "__main__":
    unittest.main()
