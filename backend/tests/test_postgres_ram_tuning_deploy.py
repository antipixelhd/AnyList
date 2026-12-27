import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
TUNING_PATH = REPO_ROOT / "ops" / "postgres_ram_tuning.py"
SERVICE_TEMPLATE = REPO_ROOT / "ops" / "preview" / "backend.service.in"
CONTROLLER_PATH = REPO_ROOT / "ops" / "preview" / "controller.py"


def _load_tuning():
    spec = importlib.util.spec_from_file_location("postgres_ram_tuning", TUNING_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PostgresRamTuningDeployTests(unittest.TestCase):
    def test_plan_from_env_refuses_unset_or_invalid_budget(self):
        tuning = _load_tuning()
        with self.assertRaises(ValueError):
            tuning.plan_from_env({})
        with self.assertRaises(ValueError):
            tuning.plan_from_env({"POSTGRES_RAM_BUDGET_MB": "0"})
        with self.assertRaises(ValueError):
            tuning.plan_from_env({"POSTGRES_RAM_BUDGET_MB": "128"})
        with self.assertRaises(ValueError):
            tuning.plan_from_env({"POSTGRES_RAM_BUDGET_MB": "not-a-number"})

    def test_plan_from_env_computes_6gb_plan_and_dry_run_does_not_write(self):
        tuning = _load_tuning()
        plan = tuning.plan_from_env({"POSTGRES_RAM_BUDGET_MB": "6144"})
        self.assertEqual(plan.shared_buffers_mb, 1536)
        self.assertEqual(plan.effective_cache_size_mb, 4608)
        self.assertEqual(plan.prewarm_budget_mb, 844)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "99-anylist-ram.conf"
            rc = tuning.main(["--budget-mb", "6144", "--write-conf", str(target)])
            self.assertEqual(rc, 0)
            self.assertFalse(target.exists())

            rc = tuning.main(["--budget-mb", "6144", "--write-conf", str(target), "--apply"])
            self.assertEqual(rc, 0)
            self.assertTrue(target.exists())
            content = target.read_text(encoding="utf-8")
            self.assertIn("shared_buffers = 1536MB", content)

    def test_preview_backend_template_wires_explicit_ram_budget(self):
        template = SERVICE_TEMPLATE.read_text(encoding="utf-8")
        controller = CONTROLLER_PATH.read_text(encoding="utf-8")
        self.assertIn("Environment=ANYLIST_RAM_BUDGET_MB=@RAM_BUDGET_MB@", template)
        self.assertIn('"@RAM_BUDGET_MB@": "512" if is_beta else "0"', controller)


if __name__ == "__main__":
    unittest.main()
