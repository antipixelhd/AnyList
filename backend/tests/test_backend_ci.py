import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class BackendCiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.script = root / 'scripts' / 'backend_ci.py'
        self.script.parent.mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[2] / 'scripts' / self.script.name, self.script)
        self.fixture = root / 'backend' / 'tests' / 'test_example.py'
        self.fixture.parent.mkdir(parents=True)
        self.report = root / 'reports' / 'shard-0.json'
        self.summary = root / 'summary.md'

    def invoke(self, *args):
        env = dict(os.environ, GITHUB_STEP_SUMMARY=str(self.summary), PYTHONIOENCODING='utf-8')
        for key in ('DATABASE_URL', 'TRACKING_TEST_DATABASE_URL', 'STATISTICS_TEST_DATABASE_URL'):
            env.pop(key, None)
        return subprocess.run([sys.executable, str(self.script), *args], env=env, timeout=30,
                              capture_output=True, encoding='utf-8')

    def run_shard(self, workers):
        return self.invoke('run', '--index', '0', '--count', '1', '--manifest', self.report,
                           '--workers', str(workers))

    def test_all_failed_workers_reach_artifact_and_combined_summary(self):
        self.fixture.write_text("""import unittest
class First(unittest.TestCase):
    def test_assertion(self):
        self.fail('<bad>\\nmore details')
class Second(unittest.TestCase):
    def test_error(self):
        raise ValueError('broken fixture')
""", encoding='utf-8')
        result = self.run_shard(2)
        self.assertEqual(result.returncode, 1, result.stderr)
        record = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(record['tests_run'], 2)
        self.assertFalse(record['successful'])
        failures = record['failures']
        self.assertEqual({item['worker'] for item in failures}, {1, 2})
        self.assertEqual({item['kind'] for item in failures}, {'FAIL', 'ERROR'})
        self.assertEqual({item['message'] for item in failures},
                         {'AssertionError: <bad>', 'ValueError: broken fixture'})
        for item in failures:
            self.assertIn('Traceback', item['traceback'])
            self.assertIn(item['test'], result.stdout)
        combined = self.invoke('verify', self.report.parent)
        self.assertNotEqual(combined.returncode, 0)
        self.assertIn('shard 1/1 worker 1', combined.stdout)
        self.assertIn('ValueError: broken fixture', combined.stdout)
        self.assertIn('AssertionError: &lt;bad&gt;', self.summary.read_text(encoding='utf-8'))

    def test_crashed_worker_does_not_hide_other_failure(self):
        self.fixture.write_text("""import os, unittest
class First(unittest.TestCase):
    def test_crash(self):
        os._exit(7)
class Second(unittest.TestCase):
    def test_other(self):
        self.fail('still visible')
""", encoding='utf-8')
        result = self.run_shard(2)
        self.assertEqual(result.returncode, 1)
        self.assertIn('WORKER ERROR', result.stdout)
        self.assertIn('still visible', result.stdout)

    def test_serial_unexpected_success_and_clean_parallel_run(self):
        self.fixture.write_text("""import unittest
class Example(unittest.TestCase):
    @unittest.expectedFailure
    def test_surprise(self):
        pass
""", encoding='utf-8')
        failed = self.run_shard(1)
        self.assertEqual(failed.returncode, 1)
        self.assertIn('UNEXPECTED SUCCESS', failed.stdout)
        self.fixture.write_text(self.fixture.read_text().replace('@unittest.expectedFailure', ''),
                                encoding='utf-8')
        passed = self.run_shard(2)
        self.assertEqual(passed.returncode, 0, passed.stderr)
        combined = self.invoke('verify', self.report.parent)
        self.assertEqual(combined.returncode, 0, combined.stderr)
        self.assertFalse(self.summary.exists())
