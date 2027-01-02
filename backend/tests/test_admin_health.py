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
    async def test_sync_recovery_requires_clean_later_run_for_same_account_and_job(self):
        import os
        from sqlalchemy import text
        from sqlalchemy.engine import make_url
        from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
        from core.admin_health import _sync_jobs_check

        url = os.getenv("STATISTICS_TEST_DATABASE_URL") or os.getenv("TRACKING_TEST_DATABASE_URL")
        if not url or not make_url(url).database.startswith("anylist_test"):
            self.skipTest("Requires disposable PostgreSQL")
        engine = create_async_engine(url)
        self.addAsyncCleanup(engine.dispose)
        async with AsyncSession(engine) as db:
            await db.execute(text("CREATE TYPE pg_temp.syncstatus AS ENUM ('pending','running','failed','completed')"))
            await db.execute(text("""CREATE TEMP TABLE sync_jobs(id serial, user_id int, source text,
                connection_id int, job_type text, status pg_temp.syncstatus, errors int, created_at timestamp,
                updated_at timestamp default now() - interval '1 hour')"""))
            await db.execute(text("""INSERT INTO sync_jobs(user_id, source, connection_id, job_type, status, errors, created_at)
                VALUES (1,'nuvio',null,'pull','failed',1,now()-interval '2 hours'),
                       (2,'nuvio',null,'pull','completed',0,now()),
                       (1,'nuvio',5,'pull','completed',0,now()),
                       (1,'nuvio',null,'push','completed',0,now()),
                       (1,'nuvio',null,'pull','completed',1,now()),
                       (1,'nuvio',null,'pull','completed',0,now()-interval '3 hours')"""))
            self.assertEqual((await _sync_jobs_check(db))["status"], "degraded")
            await db.execute(text("UPDATE sync_jobs SET errors=0 WHERE id=5"))
            report = await _sync_jobs_check(db)
            self.assertEqual(report["status"], "healthy")
            self.assertEqual(report["details"]["failed_last_24h"], 1)
            self.assertEqual(report["details"]["unresolved_last_24h"], 0)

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
