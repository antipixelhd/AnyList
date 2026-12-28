import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backend_ci


class FakePool:
    def map(self, function, payloads):
        return [function(payload) for payload in payloads]


class BackendParallelTests(unittest.TestCase):
    def worker_pass(self):
        pass

    def worker_fail(self):
        self.fail('expected')

    def test_worker_database_url_isolated_and_rejects_non_test_database(self):
        self.assertIn('anylist_test_backend_worker_2', backend_ci._worker_database_url(
            'postgresql+asyncpg://user:pass@localhost/anylist_test', 1))
        with self.assertRaises(ValueError):
            backend_ci._worker_database_url('postgresql+asyncpg://user:pass@localhost/production', 0)

    def test_local_parallel_aggregates_weighted_workers(self):
        tests = [BackendParallelTests('worker_pass') for _ in range(5)]
        with patch.object(backend_ci, 'partition', side_effect=lambda values, index, count: values[index::count]):
            with tempfile.TemporaryDirectory() as directory:
                records = backend_ci.run_local_parallel(tests, 2, Path(directory), pool=FakePool())
                self.assertTrue(all(json.loads(Path(directory, f'worker-{i}.json').read_text())['successful']
                                    for i in range(2)))
        self.assertEqual([record['index'] for record in records], [0, 1])
        self.assertEqual(sum(record['tests_run'] for record in records), 5)
        self.assertTrue(all(record['successful'] for record in records))

    def test_parallel_failure_is_reported(self):
        passing = BackendParallelTests('worker_pass')
        failing = BackendParallelTests('worker_fail')
        with patch.object(backend_ci, 'partition', side_effect=lambda values, index, count: values[index::count]):
            with tempfile.TemporaryDirectory() as directory:
                records = backend_ci.run_local_parallel([passing, failing], 2, Path(directory), pool=FakePool())
        self.assertFalse(all(record['successful'] for record in records))
        self.assertTrue(any(record['failures'] for record in records))


if __name__ == '__main__':
    unittest.main()
