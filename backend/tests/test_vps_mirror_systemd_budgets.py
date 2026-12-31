from pathlib import Path
import unittest

SYSTEMD_DIR = Path(__file__).resolve().parents[2] / "ops" / "vps-mirrors" / "systemd"


class VpsMirrorSystemdBudgetTests(unittest.TestCase):
    def test_shared_slice_defines_aggregate_budget(self):
        slice_path = SYSTEMD_DIR / "anylist-mirrors.slice"
        self.assertTrue(slice_path.exists(), "Expected anylist-mirrors.slice")
        content = slice_path.read_text(encoding="utf-8")
        for directive in ("CPUQuota=", "MemoryHigh=", "MemoryMax=", "IOWeight="):
            self.assertIn(directive, content)

    def test_all_tracked_mirror_services_enforce_slice_and_caps(self):
        services = sorted(SYSTEMD_DIR.glob("*.service"))
        self.assertGreaterEqual(len(services), 4)
        for path in services:
            content = path.read_text(encoding="utf-8")
            with self.subTest(service=path.name):
                self.assertIn("Slice=anylist-mirrors.slice", content)
                self.assertIn("Nice=15", content)
                self.assertIn("IOSchedulingClass=idle", content)
                self.assertIn("CPUQuota=", content)
                self.assertIn("MemoryHigh=", content)
                self.assertIn("MemoryMax=", content)

    def test_all_persistent_mirror_timers_have_randomized_delay(self):
        timers = sorted(SYSTEMD_DIR.glob("*.timer"))
        self.assertGreaterEqual(len(timers), 4)
        for path in timers:
            content = path.read_text(encoding="utf-8")
            if "Persistent=true" in content:
                with self.subTest(timer=path.name):
                    self.assertIn("RandomizedDelaySec=", content)


if __name__ == "__main__":
    unittest.main()
