import unittest
from unittest.mock import patch

from core.admin_health import _disk_check, _safe_revision, overall_status


class AdminHealthTests(unittest.TestCase):
    def test_overall_status_prioritizes_critical_then_degraded(self):
        self.assertEqual(overall_status([{"status": "healthy"}]), "healthy")
        self.assertEqual(overall_status([{"status": "healthy"}, {"status": "unknown"}]), "degraded")
        self.assertEqual(overall_status([{"status": "degraded"}, {"status": "critical"}]), "critical")

    def test_disk_check_uses_thresholds_without_scanning_data_directory(self):
        class Usage:
            total = 100
            used = 91
            free = 9

        with patch("core.admin_health.shutil.disk_usage", return_value=Usage()):
            result = _disk_check()
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["details"]["used_ratio"], 0.91)

    def test_disk_check_reports_unreadable_volume_without_leaking_path_error(self):
        with patch("core.admin_health.shutil.disk_usage", side_effect=PermissionError("private path")):
            result = _disk_check()
        self.assertEqual(result["status"], "unknown")
        self.assertNotIn("private path", str(result))

    def test_revision_is_bounded_and_does_not_expose_unrelated_environment(self):
        with patch("core.admin_health.settings.app_version", "a" * 200):
            result = _safe_revision()
        self.assertEqual(result["source"], "app_version")
        self.assertEqual(len(result["value"]), 128)



class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_is_shared_cached_and_refreshable(self):
        import asyncio
        from routers.admin_health import DashboardReport

        cache = DashboardReport()
        with patch("routers.admin_health.data_health_check", return_value={"name": "data_health"}) as scan:
            first, second = await asyncio.gather(cache.read(), cache.read())
            self.assertIs(first, second)
            self.assertIs(await cache.read(), first)
            scan.assert_awaited_once()
            await cache.read(refresh=True)
            self.assertEqual(scan.await_count, 2)
            cache.expires = 0
            await cache.read()
            self.assertEqual(scan.await_count, 3)

    async def test_quick_report_skips_catalogue(self):
        from unittest.mock import AsyncMock
        from core.admin_health import build_health_snapshot

        with (
            patch("core.admin_health.data_health_check") as scan,
            patch("core.admin_health._database_check", return_value={"status": "healthy"}),
            patch("core.admin_health._migration_check", return_value={"status": "healthy"}),
            patch("core.admin_health._sync_jobs_check", return_value={"status": "healthy"}),
            patch("core.admin_health.build_pipeline_snapshot", side_effect=RuntimeError),
        ):
            with patch("core.admin_health.settings.steamgriddb_api_key", "test-provider-secret"):
                quick = await build_health_snapshot(AsyncMock(), include_data=False)
            provider = next(check for check in quick["checks"] if check.get("name") == "providers")
            self.assertEqual(provider["details"], {"steamgriddb_configured": True})
            self.assertNotIn("test-provider-secret", str(quick))
            scan.assert_not_awaited()
            scan.return_value = {"name": "data_health", "status": "critical"}
            report = await build_health_snapshot(AsyncMock())
            self.assertEqual(report["status"], "critical")
            scan.assert_awaited_once()

    async def test_instance_sample_has_bounded_history_and_no_paths(self):
        from core.instance_metrics import InstanceMetrics
        sampler = InstanceMetrics()
        self.assertEqual(sampler.history.maxlen, 60)
        self.assertIsNone(sampler.read()["cpu"])
        sample = sampler.read()
        self.assertGreater(sample["memory_total"], 0)
        self.assertNotIn("path", sample)
        self.assertGreater(sample["rss"], 0)
