import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Response

from check_migrations import migration_heads
from core.admin_health import build_health_snapshot
from core.pipelines import _sync_status, build_pipeline_snapshot
from routers.admin_pipelines import get_admin_pipelines


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def __iter__(self):
        return iter(self.rows)


class AdminPipelinesTests(unittest.IsolatedAsyncioTestCase):
    def test_sync_status_maps_persisted_states_to_dashboard_states(self):
        self.assertEqual(_sync_status("completed"), "healthy")
        self.assertEqual(_sync_status("failed"), "failed")
        self.assertEqual(_sync_status("pending"), "deferred")

    async def test_pipeline_snapshot_is_bounded_and_includes_database_maintenance(self):
        now = datetime(2026, 12, 27, 12, 0)
        db = SimpleNamespace(execute=AsyncMock(side_effect=[
            _Result([{"job_type": "pull_cycle", "status": "completed", "created_at": now, "updated_at": now, "error_message": None, "job_count": 2}]),
            _Result([{"table_name": "catalogue_credits", "n_live_tup": 100, "n_dead_tup": 20, "last_autovacuum": now, "last_autoanalyze": now}]),
        ]))
        result = await build_pipeline_snapshot(db)
        self.assertEqual(result["schema_version"], 1)
        self.assertTrue(any(job["id"] == "database_maintenance" for job in result["jobs"]))
        self.assertEqual(result["summary"]["database_maintenance"]["status"], "degraded")
        self.assertLessEqual(len(result["jobs"]), 100)

    async def test_admin_endpoint_returns_no_store_pipeline_snapshot(self):
        response = Response()
        payload = {"schema_version": 1, "checked_at": "now", "jobs": [], "summary": {"total": 0, "failed": 0, "degraded": 0}}
        with patch("routers.admin_pipelines.build_pipeline_snapshot", new=AsyncMock(return_value=payload)):
            result = await get_admin_pipelines(SimpleNamespace(), response, SimpleNamespace(is_admin=True))
        self.assertEqual(result, payload)
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_health_snapshot_exposes_pipeline_and_maintenance_checks(self):
        db = SimpleNamespace()
        with (
            patch("core.admin_health._database_check", new=AsyncMock(return_value={"name": "database", "status": "healthy", "summary": "ok"})),
            patch("core.admin_health._migration_check", new=AsyncMock(return_value={"name": "migrations", "status": "healthy", "summary": "ok"})),
            patch("core.admin_health.data_health.report", new=AsyncMock(return_value={"checks": [], "tracked_titles": 0, "catalogue_records": 0, "checked_at": "now"})),
            patch("core.admin_health.build_pipeline_snapshot", new=AsyncMock(return_value={"summary": {"total": 2, "failed": 1, "degraded": 1, "database_maintenance": {"status": "degraded", "worst_dead_ratio": 0.2, "tables": []}}})),
            patch("core.admin_health._disk_check", return_value={"name": "disk", "status": "healthy", "summary": "ok"}),
        ):
            result = await build_health_snapshot(db)
        names = {check["name"] for check in result["checks"]}
        self.assertIn("pipelines", names)
        self.assertIn("database_maintenance", names)
        self.assertEqual(result["status"], "critical")

    def test_migration_head_includes_pipeline_bloat_hygiene(self):
        self.assertIn("mt167_pipeline_bloat_hygiene", migration_heads())
