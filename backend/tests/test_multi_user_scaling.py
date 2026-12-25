"""Unit & async tests for multi-user scaling, compiled codecs, stampede protection, and RAM-overlay reads."""
import asyncio
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import (
    catalogue_providers,
    fast_json,
    game_read_model,
    mdblist,
    ram_budget,
    read_model_ram,
    read_workers,
    title_detail_reader,
    tmdb,
    tvdb,
)
from core.config import Settings

_PG_TUNING_PATH = Path(__file__).resolve().parents[2] / "ops" / "postgres_ram_tuning.py"
_spec = importlib.util.spec_from_file_location("postgres_ram_tuning_scaling", _PG_TUNING_PATH)
postgres_ram_tuning = importlib.util.module_from_spec(_spec)
sys.modules["postgres_ram_tuning_scaling"] = postgres_ram_tuning
_spec.loader.exec_module(postgres_ram_tuning)


class TestCompiledCodecs(unittest.TestCase):
    def test_orjson_and_zstd_active_and_roundtrip(self):
        self.assertEqual(fast_json.CODEC_INFO["json_loads"], "orjson")
        self.assertEqual(fast_json.CODEC_INFO["compression"], "zstd")

        payload = {
            "id": 42,
            "air_at": datetime(2026, 12, 25, 18, 30, tzinfo=timezone.utc).isoformat(),
            "items": [{"name": f"Title {i}", "tags": ["a", "b", "c"]} for i in range(50)],
        }
        raw = fast_json.dumps_bytes(payload)
        self.assertIn(b"+00:00", raw)
        compressed = fast_json.compress_bytes(raw)
        self.assertLess(len(compressed), len(raw))
        restored = fast_json.loads(fast_json.decompress_bytes(compressed))
        self.assertEqual(restored["id"], 42)
        self.assertEqual(restored["air_at"], "2026-12-25T18:30:00+00:00")
        self.assertEqual(len(restored["items"]), 50)

    def test_ttl_cache_uses_fast_zstd_codec(self):
        cache = tmdb._TTLCache(maxsize=16, compressed_json=True, max_bytes=1024 * 1024)
        big = {"rows": [{"id": i, "title": f"Example Movie {i}"} for i in range(60)]}
        cache.set(("k",), big, 60.0)
        got = cache.get(("k",))
        self.assertEqual(got, big)
        # Returned object is freshly parsed and isolated from cache storage.
        got["rows"].clear()
        self.assertEqual(len(cache.get(("k",))["rows"]), 60)
        self.assertLess(cache.stats()["bytes"], cache.stats()["raw_bytes"])


class TestMultiWorkerPoolAndBudget(unittest.TestCase):
    def test_effective_database_pool_bounds_readers(self):
        cfg = Settings(
            secret_key="s",
            database_url="postgresql+asyncpg://u:p@localhost:5432/d",
            database_pool_size=16,
            database_pool_overflow=8,
            api_read_workers=2,
        )
        self.assertEqual(cfg.effective_database_pool(role="primary"), (16, 8))
        self.assertEqual(cfg.effective_database_pool(role="reader"), (8, 4))
        self.assertEqual(cfg.effective_database_pool(role="reader", reader_count=4), (4, 2))

        explicit = Settings(
            secret_key="s",
            database_url="postgresql+asyncpg://u:p@localhost:5432/d",
            database_pool_size=20,
            database_pool_overflow=10,
            database_reader_pool_size=6,
            database_reader_pool_overflow=3,
            api_read_workers=3,
        )
        self.assertEqual(explicit.effective_database_pool(role="reader"), (6, 3))

    def test_ram_budget_divides_across_primary_and_readers(self):
        self.assertEqual(ram_budget.per_process_budget_mb(0, 2), 0)
        self.assertEqual(ram_budget.per_process_budget_mb(1024, 0), 1024)
        self.assertEqual(ram_budget.per_process_budget_mb(1536, 2), 512)
        self.assertEqual(ram_budget.per_process_budget_mb(256, 3), 64)

    def test_read_worker_pool_least_inflight_routing(self):
        pool = read_workers.ReadWorkerPool(3)
        alive = type("Proc", (), {"is_alive": lambda self: True})()
        r0 = read_workers.Reader(alive, "http://127.0.0.1:9001", inflight=3)
        r1 = read_workers.Reader(alive, "http://127.0.0.1:9002", inflight=0)
        r2 = read_workers.Reader(alive, "http://127.0.0.1:9003", inflight=1)
        pool.readers = [r0, r1, r2]

        # Picks least-loaded worker (r1 with inflight=0), never r0.
        self.assertIs(pool.choose(), r1)
        r1.inflight = 1
        # Ties between r1 and r2 break via round-robin cursor.
        picked_a = pool.choose()
        picked_b = pool.choose()
        self.assertEqual({picked_a.origin, picked_b.origin}, {r1.origin, r2.origin})

        # Under high concurrency when all readers are busy, choose_or_local spills to primary (None).
        r0.inflight = 3
        r1.inflight = 2
        r2.inflight = 2
        pool.primary_inflight = 0
        self.assertIsNone(pool.choose_or_local())
        pool.primary_inflight = 1
        self.assertIsNotNone(pool.choose_or_local())

        stats = pool.stats()
        self.assertEqual(stats["configured_workers"], 3)
        self.assertEqual(stats["active_workers"], 3)
        self.assertEqual(stats["primary_inflight"], 1)
        self.assertEqual(stats["inflight_per_worker"], [3, 2, 2])

    def test_vps_connection_budget_fits_shared_preview_postgres(self):
        budget = postgres_ram_tuning.compute_connection_budget([
            postgres_ram_tuning.SlotPoolSpec("beta", primary_pool_size=16, primary_overflow=8, read_workers=2),
            postgres_ram_tuning.SlotPoolSpec("development-1", primary_pool_size=4, primary_overflow=2, read_workers=0),
            postgres_ram_tuning.SlotPoolSpec("development-2", primary_pool_size=4, primary_overflow=2, read_workers=0),
        ])
        self.assertLess(budget.total_max, 80)
        self.assertEqual(budget.per_slot_max["development-1"], 7)
        self.assertEqual(budget.per_slot_max["development-2"], 7)
        self.assertLessEqual(budget.recommended_max_connections, 100)

    def test_reader_routes_cover_readonly_profile_lists_and_discovery(self):
        from application import create_app

        app = create_app()
        routes = app.state.reader_routes
        self.assertTrue(routes.allows("/profile/public-access-status", "GET"))
        self.assertTrue(routes.allows("/profile/me", "GET"))
        self.assertTrue(routes.allows("/profile/42/stats", "GET"))
        self.assertTrue(routes.allows("/lists/public", "GET"))
        self.assertTrue(routes.allows("/lists/99", "GET"))
        self.assertTrue(routes.allows("/media/trending/movies", "GET"))
        self.assertTrue(routes.allows("/media/person/123", "GET"))
        # Rate-limited / write routes must remain on primary.
        self.assertFalse(routes.allows("/media/public/poster-wall", "GET"))
        self.assertFalse(routes.allows("/lists", "POST"))
        self.assertFalse(routes.allows("/profile/me", "PATCH"))


class TestProviderStampedeProtection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tvdb._cache.clear()
        tvdb._token_cache.clear()
        catalogue_providers._cache.clear()

    async def asyncTearDown(self):
        await tvdb.close()
        await mdblist.close()
        tvdb._cache.clear()
        tvdb._token_cache.clear()
        catalogue_providers._cache.clear()

    async def test_tvdb_get_coalesces_concurrent_cold_misses(self):
        calls = 0

        async def fake_fetch(path, api_key, params):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return {"data": {"id": 123, "name": "Severance"}}

        with patch.object(tvdb, "_fetch_once", side_effect=fake_fetch):
            results = await asyncio.gather(
                *(tvdb._get("/series/123/extended", "key-a", params={"meta": "episodes"}) for _ in range(10))
            )

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 10)
        self.assertTrue(all(r["data"]["id"] == 123 for r in results))
        # Returned dicts are independent copies.
        results[0]["data"]["name"] = "Mutated"
        self.assertEqual(results[1]["data"]["name"], "Severance")

    async def test_tvdb_cancellation_of_one_waiter_does_not_abort_others(self):
        gate = asyncio.Event()
        calls = 0

        async def fake_fetch(path, api_key, params):
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"data": {"id": 999}}

        with patch.object(tvdb, "_fetch_once", side_effect=fake_fetch):
            t1 = asyncio.create_task(tvdb._get("/series/999/extended", "key-a"))
            t2 = asyncio.create_task(tvdb._get("/series/999/extended", "key-a"))
            await asyncio.sleep(0.01)
            t1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t1
            gate.set()
            res = await t2

        self.assertEqual(calls, 1)
        self.assertEqual(res["data"]["id"], 999)

    async def test_mdblist_catalog_rating_coalesces_concurrent_misses(self):
        calls = 0
        real_client = mdblist._REAL_ASYNC_CLIENT

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return httpx.Response(
                200,
                json={
                    "provider_rating": "imdb",
                    "ratings": [{"id": 550, "rating": 88}],
                },
            )

        transport = httpx.MockTransport(handler)
        with patch.object(
            mdblist.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: real_client(transport=transport, **kwargs),
        ):
            scores = await asyncio.gather(
                *(mdblist.get_catalog_rating("secret-key", "movie", 550, "imdb") for _ in range(10))
            )

        self.assertEqual(calls, 1)
        self.assertEqual(scores, [88.0] * 10)

    async def test_provider_http_coalesces_concurrent_cacheable_misses(self):
        calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return httpx.Response(200, json={"id": 77, "name": "Hades"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            http = catalogue_providers.ProviderHTTP(client=client)
            results = await asyncio.gather(
                *(http.request("igdb", "POST", "https://api.igdb.com/v4/games", content="fields id,name;") for _ in range(8))
            )

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 8)
        results[0]["name"] = "Changed"
        self.assertEqual(results[1]["name"], "Hades")


class TestSignedInPublicRamOverlay(unittest.TestCase):
    def setUp(self):
        self._orig_budget = ram_budget.budget_manager.budget_mb
        ram_budget.budget_manager.reconfigure(budget_mb=512)
        read_model_ram.clear()

    def tearDown(self):
        ram_budget.budget_manager.reconfigure(budget_mb=self._orig_budget)
        read_model_ram.clear()

    def test_title_detail_ram_docs_skips_read_model_sql_when_push_fresh(self):
        class FakeBind:
            url = SimpleNamespace(drivername="postgresql+asyncpg", host="127.0.0.1", port=5432, database="unit")

        db = SimpleNamespace(bind=FakeBind())
        scope = read_model_ram.db_scope(db)
        read_model_ram.mark_listener_connected(scope)
        try:
            # Cold -> None.
            self.assertIsNone(title_detail_reader.ram_cached_title_docs(db, 101, episodes=False))

            # Populate both movie_detail and screen_related via helper.
            title_detail_reader._populate_title_docs_ram(
                db,
                101,
                {
                    "movie_detail": {"payload": {"credit_readiness": {}}, "revision": 5},
                    "screen_related": {"payload": [{"id": 202}], "revision": 3},
                },
            )
            hit = title_detail_reader.ram_cached_title_docs(db, 101, episodes=False)
            self.assertIsNotNone(hit)
            self.assertEqual(hit["movie_detail"]["revision"], 5)
            self.assertEqual(hit["screen_related"]["payload"], [{"id": 202}])

            # Verify attach_title_read(include_docs=False) omits read_model_documents subquery.
            from sqlalchemy import select
            from models.users import User
            from models.users import UserSettings
            from models.global_settings import GlobalSettings

            base = (
                select(User)
                .outerjoin(User.profile)
                .outerjoin(UserSettings, UserSettings.user_id == User.id)
                .outerjoin(GlobalSettings, GlobalSettings.id == 1)
            )
            q_with, names_with = title_detail_reader.attach_title_read(base, 101, 1, include_docs=True)
            q_without, names_without = title_detail_reader.attach_title_read(base, 101, 1, include_docs=False)
            self.assertIn("title_docs", names_with)
            self.assertNotIn("title_docs", names_without)
            self.assertIn("read_model_documents", str(q_with))
            self.assertNotIn("read_model_documents", str(q_without))
        finally:
            read_model_ram.mark_listener_disconnected(scope)

    def test_game_attach_overview_meta_only_omits_jsonb_payload_columns(self):
        from sqlalchemy import select
        from models.users import User
        from models.users import UserSettings
        from models.global_settings import GlobalSettings

        base = (
            select(User)
            .outerjoin(User.profile)
            .outerjoin(UserSettings, UserSettings.user_id == User.id)
            .outerjoin(GlobalSettings, GlobalSettings.id == 1)
        )
        q_full, names_full = game_read_model.attach_overview_read(
            base, 55, 1, "US", include_related=True, local_igdb=True, meta_only=False,
        )
        q_meta, names_meta = game_read_model.attach_overview_read(
            base, 55, 1, "US", include_related=True, local_igdb=True, meta_only=True,
        )
        self.assertEqual(names_full, names_meta)
        self.assertIn("overview_related_revision", names_meta)
        # Full query selects payload columns; meta_only replaces them with NULL bound params.
        self.assertIn("payload AS game_doc_payload", str(q_full))
        self.assertIn("payload AS overview_related", str(q_full))
        self.assertNotIn("payload AS game_doc_payload", str(q_meta))
        self.assertNotIn("payload AS overview_related", str(q_meta))


class TestBrowseSectionsAndGlobalSettingsCache(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_budget = ram_budget.budget_manager.budget_mb
        ram_budget.budget_manager.reconfigure(budget_mb=512)
        from core import browse_snapshot_cache, settings_store
        browse_snapshot_cache._memory.clear()
        settings_store.invalidate_global_settings_cache()

    async def asyncTearDown(self):
        from core import browse_snapshot_cache, settings_store
        browse_snapshot_cache._memory.clear()
        settings_store.invalidate_global_settings_cache()
        ram_budget.budget_manager.reconfigure(budget_mb=self._orig_budget)

    async def test_browse_sections_caches_without_mdblist_key_and_coalesces_concurrent_misses(self):
        from core import browse_snapshot_cache

        options = {
            "media_type": "movie",
            "region": "US",
            "show_anime": False,
            "key": None,
            "mdblist_key": None,
            "min_runtime": 0,
            "excluded_genres": (),
            "min_votes": 0,
            "min_popularity": 0,
            "require_release": False,
            "require_poster": False,
            "include_rereleases": False,
            "audience_curation": True,
            "unfiltered": False,
            "min_score": 0,
        }
        self.assertIsNotNone(browse_snapshot_cache.sections_identity(options))

        calls = 0

        async def fake_builder(db, viewer, **kw):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            card = {"id": 1, "type": "movie", "title": "Matrix"}
            return {
                "sections": [
                    {"filters": {"sort": s}, "results": [dict(card)]}
                    for s in ("trending", "newest", "popular", "score")
                ],
                "notice": None,
            }

        results = await asyncio.gather(
            *(browse_snapshot_cache.load_or_build_sections(None, None, options, fake_builder) for _ in range(10))
        )
        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 10)
        # Subsequent call hits RAM cache with 0 builder invocations.
        hit = await browse_snapshot_cache.load_or_build_sections(None, None, options, fake_builder)
        self.assertEqual(calls, 1)
        self.assertEqual(len(hit["sections"]), 4)

    async def test_global_settings_snapshot_cache_and_invalidation(self):
        from core import settings_store

        class FakeBind:
            url = SimpleNamespace(drivername="postgresql+asyncpg", host="127.0.0.1", port=5432, database="gs_unit")

        exec_calls = 0

        class FakeScalarResult:
            def __init__(self, row):
                self._row = row

            def scalar_one_or_none(self):
                return self._row

        class FakeDB:
            bind = FakeBind()

            def __init__(self):
                self.info = {}

            async def execute(self, stmt):
                nonlocal exec_calls
                exec_calls += 1
                return FakeScalarResult(SimpleNamespace(enable_logged_out_navigation=True, show_anime=True))

        gs1 = await settings_store.get_global_settings(FakeDB())
        self.assertTrue(gs1.enable_logged_out_navigation)
        self.assertEqual(exec_calls, 1)

        # Fresh session hits in-process snapshot cache with 0 SQL.
        gs2 = await settings_store.get_global_settings(FakeDB())
        self.assertTrue(gs2.enable_logged_out_navigation)
        self.assertEqual(exec_calls, 1)

        # Explicit invalidation forces next read to hit SQL.
        settings_store.invalidate_global_settings_cache(FakeDB())
        gs3 = await settings_store.get_global_settings(FakeDB())
        self.assertTrue(gs3.show_anime)
        self.assertEqual(exec_calls, 2)


if __name__ == "__main__":
    unittest.main()
