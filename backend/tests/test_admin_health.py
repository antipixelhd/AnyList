import unittest
from unittest.mock import patch

from core.admin_health import _disk_check, _safe_revision, overall_status
from core.data_health import CHECKS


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

    def test_expected_enrichment_gaps_are_not_health_warnings(self):
        severities = {row[0]: row[3] for row in CHECKS}
        for code in (
            "orphaned_games", "staff", "studios", "history_runtime", "provider_failures",
        ):
            self.assertEqual(severities[code], "info")
        for code in ("unmatched_titles", "genres", "country", "posters", "provider_deferred"):
            self.assertEqual(severities[code], "warning")
