import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_inventory import build_inventory, sample


class TestInventory(unittest.TestCase):
    def test_inventory_is_deterministic_and_classifies_costs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "backend" / "tests").mkdir(parents=True)
            (root / "frontend" / "tests").mkdir(parents=True)
            (root / "scripts").mkdir()
            (root / "scripts" / "backend_ci_timings.json").write_text(
                json.dumps({"default": 1, "modules": {"test_search": 3.2}, "tests": {}}),
                encoding="utf-8",
            )
            (root / "backend" / "tests" / "test_search.py").write_text("", encoding="utf-8")
            (root / "frontend" / "tests" / "search.test.mjs").write_text("", encoding="utf-8")
            (root / "backend" / "tests" / "test_other.py").write_text("", encoding="utf-8")
            (root / "frontend" / "tests" / "test_other.test.mjs").write_text("", encoding="utf-8")
            first = build_inventory(root)
            second = build_inventory(root)
            self.assertEqual(first, second)
            self.assertEqual(first["summary"]["backend"]["tests"], 2)
            search = next(row for row in first["tests"] if row["path"].endswith("test_search.py"))
            self.assertEqual(search["cost_class"], "high")
            self.assertIn("search", search["area"])
            self.assertTrue(first["overlap_candidates"])

    def test_duplicate_names_are_reported_without_declaring_them_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "backend" / "tests").mkdir(parents=True)
            (root / "frontend" / "tests").mkdir(parents=True)
            (root / "scripts").mkdir()
            (root / "backend" / "tests" / "test_browse.py").write_text("", encoding="utf-8")
            (root / "frontend" / "tests" / "test_browse.test.mjs").write_text("", encoding="utf-8")
            inventory = build_inventory(root)
            duplicate = inventory["duplicate_module_names"]
            self.assertEqual(duplicate[0]["name"], "test_browse")
            self.assertEqual(len(duplicate[0]["paths"]), 2)

    def test_sample_marks_mixed_exit_status_as_flaky(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "backend" / "tests").mkdir(parents=True)
            (root / "frontend" / "tests").mkdir(parents=True)
            command = ["fixture-command"]
            outcomes = iter([0, 1, 0])

            class Process:
                def __init__(self, code):
                    self.returncode = code
                    self.stdout = ""
                    self.stderr = ""

            with patch("test_inventory._sample_command", return_value=(command, root)), \
                 patch("test_inventory.subprocess.run", side_effect=lambda *args, **kwargs: Process(next(outcomes))):
                report = sample(root, ["fixture"], 3)
            self.assertEqual(report["flaky_targets"], ["fixture"])
            self.assertFalse(report["results"][0]["passed"])


if __name__ == "__main__":
    unittest.main()
