import importlib.util
from pathlib import Path
import unittest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci_path_filter.py"


def _load_filter():
    spec = importlib.util.spec_from_file_location("ci_path_filter", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class CiPathFilterTests(unittest.TestCase):
    def test_non_provider_backend_change_skips_media_matrix(self):
        mod = _load_filter()
        result = mod.classify_paths(["backend/core/browse.py", "backend/core/local_search_ram.py"])
        self.assertEqual(result, {"backend": True, "media": False, "frontend": False})

    def test_provider_sync_and_matrix_changes_trigger_media_matrix(self):
        mod = _load_filter()
        for path in (
            "backend/core/steam_sync.py",
            "backend/core/jellyfin.py",
            "backend/routers/webhooks.py",
            "backend/core/nuvio_projection.py",
            "backend/models/steam.py",
            "backend/migrations/versions/mt168_example.py",
            "scripts/run_media_provider_matrix.py",
        ):
            with self.subTest(path=path):
                result = mod.classify_paths([path])
                self.assertTrue(result["media"])

    def test_frontend_only_change_skips_backend_and_media(self):
        mod = _load_filter()
        result = mod.classify_paths(["frontend/src/pages/browse.astro"])
        self.assertEqual(result, {"backend": False, "media": False, "frontend": True})

    def test_wildcard_runs_everything(self):
        mod = _load_filter()
        self.assertEqual(mod.classify_paths(["*"]), {"backend": True, "media": True, "frontend": True})

    def test_ci_workflow_change_runs_all_and_force_media_covers_main_beta_pushes(self):
        mod = _load_filter()
        self.assertEqual(
            mod.classify_paths([".github/workflows/ci.yml"]),
            {"backend": True, "media": True, "frontend": True},
        )
        self.assertEqual(
            mod.classify_paths(["backend/core/browse.py"], force_media=True),
            {"backend": True, "media": True, "frontend": False},
        )


if __name__ == "__main__":
    unittest.main()
