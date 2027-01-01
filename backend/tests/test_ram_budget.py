"""Unit tests for variable RAM budget, soft-limit warnings, warmer, and Postgres tuning."""
import importlib.util
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import local_search_ram, ram_budget, ram_warmer, read_model_ram, tmdb

_PG_TUNING_PATH = Path(__file__).resolve().parents[2] / "ops" / "postgres_ram_tuning.py"
_spec = importlib.util.spec_from_file_location("postgres_ram_tuning", _PG_TUNING_PATH)
postgres_ram_tuning = importlib.util.module_from_spec(_spec)
sys.modules["postgres_ram_tuning"] = postgres_ram_tuning
_spec.loader.exec_module(postgres_ram_tuning)


class TestPostgresRamTuning(unittest.TestCase):
    def test_scales_cleanly_from_small_to_10gb_and_caps_safely(self):
        small = postgres_ram_tuning.compute_postgres_ram_plan(512, max_connections=100)
        self.assertEqual(small.shared_buffers_mb, 128)
        self.assertEqual(small.effective_cache_size_mb, 384)
        self.assertEqual(small.work_mem_mb, 4)
        self.assertEqual(small.maintenance_work_mem_mb, 64)
        self.assertEqual(small.random_page_cost, 1.1)

        six_gb = postgres_ram_tuning.compute_postgres_ram_plan(6144, max_connections=100)
        self.assertEqual(six_gb.shared_buffers_mb, 1536)
        self.assertEqual(six_gb.effective_cache_size_mb, 4608)
        self.assertEqual(six_gb.maintenance_work_mem_mb, 384)
        self.assertGreaterEqual(six_gb.work_mem_mb, 16)

        ten_gb = postgres_ram_tuning.compute_postgres_ram_plan(10240, max_connections=100)
        self.assertEqual(ten_gb.shared_buffers_mb, 2560)
        self.assertEqual(ten_gb.effective_cache_size_mb, 7680)
        self.assertEqual(ten_gb.maintenance_work_mem_mb, 640)
        self.assertEqual(ten_gb.work_mem_mb, 32)
        self.assertEqual(ten_gb.wal_buffers_mb, 16)
        self.assertEqual(ten_gb.prewarm_budget_mb, 1408)

        huge = postgres_ram_tuning.compute_postgres_ram_plan(65536, max_connections=100)
        self.assertLessEqual(huge.shared_buffers_mb, 8192)
        self.assertLessEqual(huge.maintenance_work_mem_mb, 1024)
        self.assertLessEqual(huge.work_mem_mb, 64)

    def test_renders_conf_and_docker_args(self):
        plan = postgres_ram_tuning.compute_postgres_ram_plan(10240)
        conf = plan.render_conf()
        self.assertIn("shared_buffers = 2560MB", conf)
        self.assertIn("effective_cache_size = 7680MB", conf)
        self.assertIn("work_mem = 32MB", conf)
        self.assertIn("maintenance_work_mem = 640MB", conf)
        args = plan.render_docker_args()
        self.assertIn("shared_buffers=2560MB", args)
        self.assertIn("max_connections=100", args)


class TestRamBudget(unittest.TestCase):
    def setUp(self):
        self._orig_budget = ram_budget.budget_manager.budget_mb
        self._orig_wiggle = ram_budget.budget_manager.wiggle_ratio
        self._orig_warn = ram_budget.budget_manager.warn_ratio
        ram_budget.budget_manager.clear_all()
        ram_budget.budget_manager.reset_warnings()

    def tearDown(self):
        ram_budget.budget_manager.reconfigure(
            budget_mb=self._orig_budget,
            wiggle_ratio=self._orig_wiggle,
            warn_ratio=self._orig_warn,
            warmer_enabled=None,
        )
        ram_budget.budget_manager.clear_all()
        ram_budget.budget_manager.reset_warnings()

    def test_zero_budget_preserves_legacy_and_disables_optional_tiers(self):
        allocs, headroom = ram_budget.compute_allocations(0)
        self.assertEqual(headroom, 0.0)
        self.assertFalse(allocs["read_models"].enabled)
        self.assertFalse(allocs["local_search"].enabled)
        self.assertFalse(allocs["stats_overviews"].enabled)
        self.assertTrue(allocs["tmdb_http"].enabled)
        self.assertEqual(allocs["tmdb_http"].maxsize, 2000)
        self.assertFalse(ram_budget.compute_warmer_config(0).enabled)

    def test_small_budget_gates_optional_tiers_and_large_budget_never_wastes_ram(self):
        tiny, _ = ram_budget.compute_allocations(32)
        self.assertFalse(tiny["read_models"].enabled)
        self.assertFalse(tiny["local_search"].enabled)
        self.assertTrue(tiny["tmdb_http"].enabled)

        medium, _ = ram_budget.compute_allocations(512)
        self.assertTrue(medium["read_models"].enabled)
        self.assertTrue(medium["local_search"].enabled)
        self.assertTrue(medium["stats_overviews"].enabled)
        self.assertTrue(ram_budget.compute_warmer_config(512).enabled)

        huge, headroom = ram_budget.compute_allocations(16384)
        for name, policy in ram_budget.POLICIES.items():
            self.assertLessEqual(huge[name].allocated_mb, policy.efficient_max_mb + 0.01)
        # Oversized 16 GiB budget leaves unused headroom instead of bloating caches.
        self.assertGreater(headroom, 10000.0)

    def test_first_warning_at_clock_zero_starts_the_cooldown(self):
        manager = ram_budget.RamBudgetManager()
        cooldown = ram_budget._WARNING_COOLDOWN_SECONDS
        with patch.object(ram_budget, "time", wraps=ram_budget.time) as clock:
            for now, expected in ((0.0, 1), (cooldown - 1, 1), (cooldown, 2)):
                clock.monotonic.return_value = now
                manager.observe_usage("tmdb_http", 100, 100, 120)
                self.assertEqual(len(manager.snapshot()["recent_warnings"]), expected)

    def test_soft_limit_warnings_and_wiggle_room_eviction(self):
        ram_budget.budget_manager.reconfigure(budget_mb=1024, wiggle_ratio=1.25, warn_ratio=0.80)
        cache = tmdb._TTLCache(maxsize=100, compressed_json=True, max_bytes=1024)
        # Attach a tiny custom soft/hard limit directly to exercise soft warning + wiggle room.
        alloc = ram_budget.SubsystemAllocation(
            name="tmdb_http",
            enabled=True,
            maxsize=500,
            soft_max_bytes=8 * 1024,
            hard_max_bytes=10 * 1024,
            allocated_mb=0.01,
            efficient_max_mb=256.0,
        )
        cache._budget_name = "tmdb_http"
        cache.apply_allocation(alloc, manager=ram_budget.budget_manager)

        # Pseudo-random hex blobs that do not compress trivially so size grows predictably.
        import hashlib
        for i in range(40):
            blob = "".join(hashlib.sha256(f"{i}:{j}".encode()).hexdigest() for j in range(30))
            payload = {"id": i, "data": blob}
            cache.set((i,), payload, 60.0)

        # Should absorb bursts above soft_max_bytes up to hard_max_bytes (wiggle room),
        # never exceeding hard_max_bytes, and emit structured warnings.
        self.assertLessEqual(cache.total_bytes, alloc.hard_max_bytes)
        self.assertGreater(cache.stats()["evictions"], 0)
        snap = ram_budget.budget_manager.snapshot()
        levels = {w["level"] for w in snap["recent_warnings"]}
        self.assertTrue(levels & {"soft_approaching", "soft_exceeded"})

    def test_dynamic_reconfigure_enables_and_disables_read_model_and_search_ram(self):
        ram_budget.budget_manager.reconfigure(budget_mb=0)
        self.assertFalse(read_model_ram.enabled())
        self.assertFalse(local_search_ram.enabled())

        ram_budget.budget_manager.reconfigure(budget_mb=512)
        self.assertTrue(read_model_ram.enabled())
        self.assertTrue(local_search_ram.enabled())
        self.assertTrue(read_model_ram.stats_enabled())

        # Reconfiguring back down to 0 clears and disables optional tiers cleanly.
        ram_budget.budget_manager.reconfigure(budget_mb=0)
        self.assertFalse(read_model_ram.enabled())
        self.assertFalse(local_search_ram.enabled())


class TestWarmerHelpers(unittest.TestCase):
    def test_parse_pg_size_mb(self):
        self.assertEqual(ram_warmer.parse_pg_size_mb("2560MB"), 2560)
        self.assertEqual(ram_warmer.parse_pg_size_mb("2GB"), 2048)
        self.assertEqual(ram_warmer.parse_pg_size_mb("128MB"), 128)
        self.assertEqual(ram_warmer.parse_pg_size_mb("16384kB"), 16)
        self.assertIsNone(ram_warmer.parse_pg_size_mb(""))

    def test_touch_tracker_ranks_decays_and_bounds(self):
        tracker = ram_warmer.TouchTracker(max_keys=20)
        for _ in range(5):
            tracker.record("read_model", "movie_detail:1:original:3")
        tracker.record("read_model", "movie_detail:2:original:3")
        self.assertEqual(tracker.top("read_model", 2), ["movie_detail:1:original:3", "movie_detail:2:original:3"])
        for i in range(40):
            tracker.record("read_model", f"other:{i}")
        self.assertLessEqual(tracker.size(), 20)
        tracker.decay(0.5)
        self.assertGreater(tracker.size(), 0)


class TestPushInvalidationAndCoalescer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_budget = ram_budget.budget_manager.budget_mb
        ram_budget.budget_manager.reconfigure(budget_mb=512)
        read_model_ram.clear()

    async def asyncTearDown(self):
        ram_budget.budget_manager.reconfigure(budget_mb=self._orig_budget)
        read_model_ram.clear()
        from core.rebuild_coalescer import coalescer
        coalescer.reset()

    async def test_push_listener_enables_zero_sql_and_invalidates_exact_and_wildcard(self):
        class FakeBind:
            url = type("U", (), {"drivername": "postgresql+asyncpg", "host": "127.0.0.1", "port": 5432, "database": "unit"})()

        class FakeDB:
            bind = FakeBind()

        db = FakeDB()
        scope = read_model_ram.db_scope(db)
        read_model_ram.mark_listener_connected(scope)
        try:
            read_model_ram.put_document(db, "movie_detail", "10", "original", 3, payload={"t": "A"}, revision=1)
            read_model_ram.put_document(db, "movie_detail", "11", "original", 3, payload={"t": "B"}, revision=1)
            hit = read_model_ram.get_push_fresh_document(db, "movie_detail", "10", "original", 3)
            self.assertIsNotNone(hit)
            self.assertEqual(hit[0]["t"], "A")

            # Exact push invalidation evicts only key 10, leaving key 11 warm.
            read_model_ram.apply_invalidation_payload(scope, "movie_detail|10|original|3")
            self.assertIsNone(read_model_ram.get_push_fresh_document(db, "movie_detail", "10", "original", 3))
            self.assertIsNotNone(read_model_ram.get_push_fresh_document(db, "movie_detail", "11", "original", 3))

            # Wildcard invalidation clears everything.
            read_model_ram.apply_invalidation_payload(scope, "*")
            self.assertIsNone(read_model_ram.get_push_fresh_document(db, "movie_detail", "11", "original", 3))
        finally:
            read_model_ram.mark_listener_disconnected(scope)

    async def test_rebuild_coalescer_merges_bursts_and_preserves_trailing_edge(self):
        import asyncio
        from core.rebuild_coalescer import RebuildCoalescer

        c = RebuildCoalescer()
        runs = []

        async def work(tag):
            runs.append(tag)
            await asyncio.sleep(0.03)

        # 5 rapid bursts collapse into 1 execution with the latest runner.
        for i in range(5):
            c.schedule("profile_list", 42, lambda i=i: work(f"burst-{i}"), delay=0.04)
        await asyncio.sleep(0.06)
        # While burst-4 is running, a new write arrives -> triggers exactly 1 trailing rerun.
        c.schedule("profile_list", 42, lambda: work("trailing"), delay=0.04)
        await asyncio.sleep(0.12)
        self.assertEqual(runs, ["burst-4", "trailing"])
        stats = c.stats()
        self.assertEqual(stats["executed"], 2)
        self.assertEqual(stats["trailing_reruns"], 1)
        self.assertGreaterEqual(stats["coalesced"], 5)


if __name__ == "__main__":
    unittest.main()
