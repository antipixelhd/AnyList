"""Tests for the shared headroom gate, coalescer throttling, hot-set prioritization, and impact prefilter."""
import asyncio
from pathlib import Path
import sys
import time
import types
import unittest

from core.headroom import HeadroomGate, HeadroomMiddleware, HeadroomMode, headroom_gate
from core import ram_warmer
from core.ram_budget import budget_manager
from core.rebuild_coalescer import RebuildCoalescer


class HeadroomGateTests(unittest.TestCase):
    def test_three_state_classification_and_tiers(self):
        gate = HeadroomGate(
            moderate_inflight=4,
            high_inflight=10,
            moderate_pg_active=3,
            high_pg_active=8,
        )
        gate._read_cpu_utilization = lambda: None
        gate._read_load_per_cpu = lambda: None
        # Default / idle -> HIGH
        self.assertEqual(gate.snapshot().mode, HeadroomMode.HIGH)
        self.assertTrue(gate.allows("critical"))
        self.assertTrue(gate.allows("fast_lane"))
        self.assertTrue(gate.allows("proactive_rebuild"))
        self.assertTrue(gate.allows("relation_fanout"))
        self.assertTrue(gate.allows("warmer"))
        self.assertEqual(gate.debounce_multiplier(), 1.0)
        docs, cpu_s, wall_s, hot_only = gate.proactive_budget(doc_budget=16, cpu_budget_s=1.0, wall_budget_s=2.0)
        self.assertEqual((docs, cpu_s, wall_s, hot_only), (16, 1.0, 2.0, False))

        # Moderate inflight -> MODERATE
        for _ in range(4):
            gate.begin_request()
        self.assertEqual(gate.snapshot().mode, HeadroomMode.MODERATE)
        self.assertTrue(gate.allows("critical"))
        self.assertTrue(gate.allows("fast_lane"))
        self.assertFalse(gate.allows("proactive_rebuild"))
        self.assertFalse(gate.allows("relation_fanout"))
        self.assertFalse(gate.allows("warmer"))
        self.assertEqual(gate.debounce_multiplier(), 3.0)
        docs, cpu_s, wall_s, hot_only = gate.proactive_budget(doc_budget=16, cpu_budget_s=1.0, wall_budget_s=2.0)
        self.assertEqual((docs, cpu_s, wall_s, hot_only), (5, 0.5, 1.0, True))

        # High inflight -> CONSTRAINED
        for _ in range(6):
            gate.begin_request()
        self.assertEqual(gate.snapshot().mode, HeadroomMode.CONSTRAINED)
        self.assertTrue(gate.allows("critical"))
        self.assertFalse(gate.allows("fast_lane"))
        self.assertFalse(gate.allows("proactive_rebuild"))
        self.assertFalse(gate.allows("relation_fanout"))
        self.assertEqual(gate.debounce_multiplier(), 8.0)
        docs, cpu_s, wall_s, hot_only = gate.proactive_budget(doc_budget=16, cpu_budget_s=1.0, wall_budget_s=2.0)
        self.assertEqual((docs, cpu_s, wall_s, hot_only), (0, 0.0, 0.0, True))

        # Drain requests -> back to HIGH, PG active alone can trigger MODERATE/CONSTRAINED
        for _ in range(10):
            gate.end_request()
        self.assertEqual(gate.snapshot().mode, HeadroomMode.HIGH)
        gate.record_pg_active(8)
        self.assertEqual(gate.snapshot().mode, HeadroomMode.CONSTRAINED)
        gate.record_pg_active(0)
        self.assertEqual(gate.snapshot().mode, HeadroomMode.HIGH)

    def test_hot_read_model_tracking(self):
        orig_budget = budget_manager.budget_mb
        try:
            budget_manager.reconfigure(budget_mb=256)
            ram_warmer._touches.clear()
            self.assertFalse(ram_warmer.is_hot_read_model("game_detail", "42", "public", 4))
            ram_warmer.record_touch("read_model", "game_detail:42:public:4")
            self.assertTrue(ram_warmer.is_hot_read_model("game_detail", "42", "public", 4))
            self.assertIn("game_detail:42:public:4", ram_warmer.hot_read_model_keys(10))
        finally:
            ram_warmer._touches.clear()
            budget_manager.reconfigure(budget_mb=orig_budget)

    def test_cross_process_heartbeat_visibility_and_expiry(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            hb = Path(td) / "headroom.json"
            api_gate = HeadroomGate(moderate_inflight=5, high_inflight=15)
            api_gate._read_cpu_utilization = lambda: None
            api_gate._read_load_per_cpu = lambda: None
            api_gate._heartbeat_path = hb
            for _ in range(16):
                api_gate.begin_request()
            self.assertTrue(api_gate.write_heartbeat())

            worker_gate = HeadroomGate(sample_ttl_s=0.05, moderate_inflight=5, high_inflight=15)
            worker_gate._read_cpu_utilization = lambda: None
            worker_gate._read_load_per_cpu = lambda: None
            worker_gate._heartbeat_path = hb
            snap = worker_gate.snapshot()
            self.assertEqual(snap.inflight_requests, 16)
            self.assertEqual(snap.mode, HeadroomMode.CONSTRAINED)

            # Stale heartbeat (>10s old) is ignored so a crashed API never freezes workers
            hb.write_text(json.dumps({"ts": time.time() - 30.0, "inflight": 50}), encoding="ascii")
            worker_gate._last_sys_sample_at = 0.0
            snap2 = worker_gate.snapshot()
            self.assertEqual(snap2.inflight_requests, 0)
            self.assertEqual(snap2.mode, HeadroomMode.HIGH)


class HeadroomAsyncTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        headroom_gate.reset()

    async def test_middleware_tracks_foreground_only(self):
        seen_inflight = []

        async def app(scope, receive, send):
            seen_inflight.append(headroom_gate.snapshot().inflight_requests)

        mw = HeadroomMiddleware(app)
        await mw({"type": "http", "path": "/health"}, None, None)
        await mw({"type": "http", "path": "/admin/health"}, None, None)
        await mw({"type": "http", "path": "/games/42"}, None, None)
        self.assertEqual(seen_inflight, [0, 0, 1])
        self.assertEqual(headroom_gate.snapshot().inflight_requests, 0)

    async def test_coalescer_respects_constrained_headroom(self):
        coalescer = RebuildCoalescer()
        runs = 0

        async def runner():
            nonlocal runs
            runs += 1

        headroom_gate.set_override(HeadroomMode.CONSTRAINED)
        coalescer.schedule("game_public_detail", 1, runner, delay=0.01)
        await asyncio.sleep(0.12)
        # Should have deferred at least once while CONSTRAINED
        self.assertGreaterEqual(coalescer.stats()["deferred_for_headroom"], 1)
        headroom_gate.set_override(HeadroomMode.HIGH)
        # Wait for the deferred task to finish
        for task in list(coalescer._timers.values()):
            await task
        await asyncio.sleep(0.05)
        self.assertEqual(runs, 1)


class ImpactPrefilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        impact_dir = Path(__file__).resolve().parents[2] / "ops/vps-mirrors/installed/anylist-igdb-local-323"
        if str(impact_dir) not in sys.path:
            sys.path.insert(0, str(impact_dir))
        sys.modules.setdefault("fcntl", types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lambda *a, **kw: None))
        import impact_publish  # noqa: PLC0415
        cls.impact_publish = impact_publish

    def test_is_definitely_unchanged_safety(self):
        now = int(time.time())
        base_info = {
            "stamp": now - 500,
            "checksum": "abc",
            "blocked": False,
            "scope": "tracked",
            "data": {"id": 1, "name": "Test", "summary": "Old", "game_type": 0},
            "reasons": [],
            "blocking": [],
            "clocks": {"summary": now - 500, "name": now - 500, "game_type": now - 500},
            "former": [],
            "cover_url": None,
            "cover_stamp": 0,
        }
        prev_cov = {"webhook_fields": {"summary": now - 100, "name": now - 100, "game_type": now - 100}}
        ent_attrs = {"igdb_id": 1, "game_class": "game"}

        # Older timestamps -> provably unchanged
        self.assertTrue(
            self.impact_publish.is_definitely_unchanged(
                1, ("ready", 2, 2, base_info), ent_attrs, None, {}, [], 0, prev_cov, now
            )
        )

        # Newer summary timestamp -> NOT unchanged (must run apply_one)
        newer = {**base_info, "clocks": {**base_info["clocks"], "summary": now - 10}}
        self.assertFalse(
            self.impact_publish.is_definitely_unchanged(
                1, ("ready", 2, 2, newer), ent_attrs, None, {}, [], 0, prev_cov, now
            )
        )

        # Blocked / deletion -> NEVER skipped
        blocked = {**base_info, "blocked": True}
        self.assertFalse(
            self.impact_publish.is_definitely_unchanged(
                1, ("ready", 2, 2, blocked), ent_attrs, None, {}, [], 0, prev_cov, now
            )
        )

        # Excluded scope -> NEVER skipped
        excluded = {**base_info, "scope": "excluded"}
        self.assertFalse(
            self.impact_publish.is_definitely_unchanged(
                1, ("ready", 2, 2, excluded), ent_attrs, None, {}, [], 0, prev_cov, now
            )
        )

        # Newer similar_games timestamp -> NOT unchanged
        rel_info = {
            **base_info,
            "data": {**base_info["data"], "similar_games": [2, 3]},
            "clocks": {**base_info["clocks"], "similar_games": now - 5},
        }
        self.assertFalse(
            self.impact_publish.is_definitely_unchanged(
                1, ("ready", 2, 2, rel_info), ent_attrs, None, {}, [], 0, prev_cov, now
            )
        )


if __name__ == "__main__":
    unittest.main()
