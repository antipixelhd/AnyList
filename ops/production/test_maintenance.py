"""Unit tests for AnyList production maintenance mode helper."""
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import unittest

MODULE_PATH = Path(__file__).resolve().parent / "maintenance.py"
SPEC = importlib.util.spec_from_file_location("production_maintenance", MODULE_PATH)
maintenance = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(maintenance)


class MaintenanceHelperTests(unittest.TestCase):
    def test_relative_and_iso_eta_parsing(self):
        now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(maintenance.parse_eta("+45m", now=now), "2027-01-02T01:45:00Z")
        self.assertEqual(maintenance.parse_eta("+2h", now=now), "2027-01-02T03:00:00Z")
        self.assertEqual(maintenance.parse_eta("2027-01-02T02:30:00+01:00", now=now), "2027-01-02T01:30:00Z")

    def test_percent_and_count_progress_updates(self):
        now = datetime(2027, 1, 2, 1, 0, 0, tzinfo=timezone.utc)
        initial = maintenance.build_status(
            None,
            active=True,
            title="Upgrading AnyList",
            eta="+30m",
            percent=15,
            label="Preparing backup",
            now=now,
        )
        self.assertTrue(initial["active"])
        self.assertEqual(initial["started_at"], "2027-01-02T01:00:00Z")
        self.assertEqual(initial["eta"], "2027-01-02T01:30:00Z")
        self.assertEqual(initial["progress"], {"label": "Preparing backup", "percent": 15.0})

        updated = maintenance.build_status(
            initial,
            active=True,
            current=4120,
            total=6668,
            unit="movies",
            label="Importing verified films",
            now=datetime(2027, 1, 2, 1, 10, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(updated["started_at"], "2027-01-02T01:00:00Z")
        self.assertEqual(updated["eta"], "2027-01-02T01:30:00Z")
        self.assertEqual(
            updated["progress"],
            {"label": "Importing verified films", "current": 4120, "total": 6668, "unit": "movies"},
        )

    def test_routes_include_503_no_store_and_slot_restore(self):
        maint = maintenance.maintenance_route(retry_after=180)
        self.assertIn("status 503", maint)
        self.assertIn('Retry-After "180"', maint)
        self.assertIn('Cloudflare-CDN-Cache-Control "no-store"', maint)
        self.assertIn("/__maintenance", maint)
        self.assertIn('{"maintenance":true', maint)

        self.assertIn("reverse_proxy anylist-app-1:7330", maintenance.normal_route("blue"))
        self.assertIn("reverse_proxy anylist-green-1:7330", maintenance.normal_route("green"))


if __name__ == "__main__":
    unittest.main()
