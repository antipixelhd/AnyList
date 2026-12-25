"""PostgreSQL integration tests for RAM-resident read models, invalidation, and warmer."""
import importlib
import os
from pathlib import Path
import sys
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event

from core import ram_budget, ram_warmer, read_model_ram, read_models
import test_statistics_pg as fixture


@unittest.skipUnless(fixture.URL, "Requires disposable PostgreSQL")
class TestRamBudgetPostgreSQL(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_budget = ram_budget.budget_manager.budget_mb
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)
        await self._migrate("upgrade")
        ram_budget.budget_manager.clear_all()
        ram_budget.budget_manager.reset_warnings()
        ram_budget.budget_manager.reconfigure(budget_mb=512)

    async def asyncTearDown(self):
        ram_budget.budget_manager.reconfigure(budget_mb=self._orig_budget)
        ram_budget.budget_manager.clear_all()
        ram_budget.budget_manager.reset_warnings()
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def _migrate(self, direction):
        def run(conn):
            with Operations.context(MigrationContext.configure(conn)):
                names = (
                    "mt108_read_model_foundation",
                    "mt147_read_model_push_invalidation",
                    "mt150_read_model_field_scopes",
                    "mt164_rm_ram_notify",
                )
                for name in (names if direction == "upgrade" else reversed(names)):
                    migration = importlib.import_module("migrations.versions." + name)
                    getattr(migration, direction)()

        async with self.engine.begin() as conn:
            await conn.run_sync(run)

    async def test_read_document_uses_ram_revision_check_and_invalidates_on_publish(self):
        key = read_models.DocumentKey("movie_detail", str(self.media_id), "original", 3)
        source = read_models.Source("media", self.media_id)

        async with self.Session.begin() as db:
            revs = await read_models.observe_sources(db, [source])
            ok = await read_models.publish(db, key, revs, {"title": "Version 1", "big": "x" * 2000})
            self.assertTrue(ok)

        sql_log: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            sql_log.append(statement)

        event.listen(self.engine.sync_engine, "before_cursor_execute", _capture)
        try:
            # First read populates compressed RAM cache via full payload SELECT.
            async with self.Session() as db:
                doc1 = await read_models.read_document(db, key, allow_stale=False)
                self.assertIsNotNone(doc1)
                self.assertEqual(doc1.payload["title"], "Version 1")
            self.assertTrue(any("document.payload" in q for q in sql_log))

            # Second read hits RAM after tiny revision-only SELECT (no payload transfer!).
            sql_log.clear()
            async with self.Session() as db:
                doc2 = await read_models.read_document(db, key, allow_stale=False)
                self.assertIsNotNone(doc2)
                self.assertEqual(doc2.payload["title"], "Version 1")
            self.assertFalse(any("document.payload" in q for q in sql_log))
            self.assertTrue(any("document.revision" in q for q in sql_log))

            # Publishing a new revision immediately invalidates RAM and returns fresh payload.
            async with self.Session.begin() as db:
                revs = await read_models.observe_sources(db, [source])
                ok = await read_models.publish(db, key, revs, {"title": "Version 2", "big": "y" * 2000})
                self.assertTrue(ok)

            async with self.Session() as db:
                doc3 = await read_models.read_document(db, key, allow_stale=False)
                self.assertIsNotNone(doc3)
                self.assertEqual(doc3.payload["title"], "Version 2")
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", _capture)

    async def test_game_browse_immutable_and_manifest_zero_sql_fast_path(self):
        manifest_key = read_models.DocumentKey("game_browse_feed", "trending", "manifest", 1)
        page_key = read_models.DocumentKey("game_browse_feed", "trending", "g:abc123:page:0", 1)
        source = read_models.Source("game_browse_feed", 42)

        async with self.Session.begin() as db:
            revs = await read_models.observe_sources(db, [source])
            await read_models.publish(db, manifest_key, revs, {"generation": "abc123", "rows": [{"id": 1}]})
            await read_models.publish(db, page_key, revs, {"generation": "abc123", "rows": [{"id": 1}]})

        # Warm both into RAM
        async with self.Session() as db:
            self.assertIsNotNone(await read_models.read_document(db, manifest_key))
            self.assertIsNotNone(await read_models.read_document(db, page_key))

        sql_log: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            sql_log.append(statement)

        event.listen(self.engine.sync_engine, "before_cursor_execute", _capture)
        try:
            async with self.Session() as db:
                m = await read_models.read_document(db, manifest_key)
                p = await read_models.read_document(db, page_key)
                self.assertEqual(m.payload["generation"], "abc123")
                self.assertEqual(p.payload["generation"], "abc123")
            # Zero SQL statements executed on warm public game_browse_feed hits!
            self.assertEqual(sql_log, [])
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", _capture)

    async def test_ram_warmer_warms_priority_read_models(self):
        key = read_models.DocumentKey("movie_detail", str(self.media_id), "original", 3)
        source = read_models.Source("media", self.media_id)
        async with self.Session.begin() as db:
            revs = await read_models.observe_sources(db, [source])
            await read_models.publish(db, key, revs, {"title": "Warmed Movie", "pad": "z" * 1500})

        read_model_ram.clear()
        result = await ram_warmer.warm_once(factory=self.Session)
        self.assertGreaterEqual(result["read_models_warmed"], 1)
        self.assertGreaterEqual(result["runs"], 1)
        async with self.Session() as db:
            entry = read_model_ram.get_document_entry(db, key.namespace, key.identity, key.variant, key.schema_version)
            self.assertIsNotNone(entry)
            self.assertEqual(entry["payload"]["title"], "Warmed Movie")


    async def test_mt164_notify_trigger_drives_zero_sql_push_invalidation(self):
        import asyncio

        key = read_models.DocumentKey("movie_detail", str(self.media_id), "original", 3)
        source = read_models.Source("media", self.media_id)
        async with self.Session.begin() as db:
            revs = await read_models.observe_sources(db, [source])
            await read_models.publish(db, key, revs, {"title": "Push V1", "pad": "a" * 1000})

        scope = read_model_ram.scope_from_url(self.engine.url)
        received = asyncio.Event()
        async with self.engine.connect() as listen_conn:
            listen_conn = await listen_conn.execution_options(isolation_level="AUTOCOMMIT")
            raw = await listen_conn.get_raw_connection()
            driver_conn = raw.driver_connection

            def _on_notify(_c, _pid, _ch, payload):
                read_model_ram.apply_invalidation_payload(scope, payload)
                received.set()

            await driver_conn.add_listener(read_model_ram.RM_NOTIFY_CHANNEL, _on_notify)
            read_model_ram.mark_listener_connected(scope)
            try:
                # Populate RAM after LISTEN became active.
                async with self.Session() as db:
                    doc1 = await read_models.read_document(db, key, allow_stale=False)
                    self.assertEqual(doc1.payload["title"], "Push V1")

                # Second read executes ZERO SQL statements!
                sql_log: list[str] = []

                def _capture(conn, cursor, statement, parameters, context, executemany):
                    sql_log.append(statement)

                event.listen(self.engine.sync_engine, "before_cursor_execute", _capture)
                try:
                    async with self.Session() as db:
                        doc2 = await read_models.read_document(db, key, allow_stale=False)
                        self.assertEqual(doc2.payload["title"], "Push V1")
                    self.assertEqual(sql_log, [])
                finally:
                    event.remove(self.engine.sync_engine, "before_cursor_execute", _capture)

                # Updating read_model_documents fires mt164 NOTIFY and evicts RAM immediately.
                async with self.Session.begin() as db:
                    revs = await read_models.observe_sources(db, [source])
                    await read_models.publish(db, key, revs, {"title": "Push V2", "pad": "b" * 1000})

                await asyncio.wait_for(received.wait(), timeout=3.0)
                async with self.Session() as db:
                    doc3 = await read_models.read_document(db, key, allow_stale=False)
                    self.assertEqual(doc3.payload["title"], "Push V2")
            finally:
                read_model_ram.mark_listener_disconnected(scope)
                await driver_conn.remove_listener(read_model_ram.RM_NOTIFY_CHANNEL, _on_notify)


if __name__ == "__main__":
    unittest.main()
