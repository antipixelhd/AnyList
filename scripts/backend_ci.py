"""Run the full unittest inventory in isolated CI jobs and verify completeness.

Local tests can still use `python -m unittest discover -s tests` unchanged.
CI uses Python 3.13 and the same discovery, fixtures, migrations and skip rules.
"""
import argparse
import asyncio
import json
import multiprocessing
import os
import re
import sys
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def _timing_data():
    path = Path(__file__).with_name("backend_ci_timings.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"default": 1.0, "modules": {}, "tests": {}}


def _test_weight(test, timings):
    test_id = test if isinstance(test, str) else test.id()
    exact = timings.get("tests", {}).get(test_id)
    if exact is not None:
        return float(exact)
    module = test_id.split(".", 1)[0]
    return float(timings.get("modules", {}).get(module, timings.get("default", 1.0)))


def partition(tests, index, count):
    if count < 1 or not 0 <= index < count:
        raise ValueError('Shard index must be in 0..count-1')
    # Longest-processing-time first bin packing keeps all assignments stable while
    # balancing measured fixture costs instead of relying on test count alone.
    timings = _timing_data()
    bins = [[] for _ in range(count)]
    loads = [0.0] * count
    weighted = sorted(
        enumerate(tests),
        key=lambda item: (-_test_weight(item[1], timings), item[0]),
    )
    for position, test in weighted:
        target = min(range(count), key=lambda shard: (loads[shard], shard))
        bins[target].append((position, test))
        loads[target] += _test_weight(test, timings)
    for bucket in bins:
        bucket.sort(key=lambda item: item[0])
    return [test for _, test in bins[index]]


def run_suite(tests, index, count, manifest, runner=None):
    if not tests:
        raise ValueError('No backend tests discovered')
    selected = partition(tests, index, count)
    print(f'Backend shard {index+1}/{count}: {len(selected)} of {len(tests)} tests', flush=True)
    start = time.perf_counter()
    result = (runner or unittest.TextTestRunner(verbosity=1, durations=30)).run(unittest.TestSuite(selected))
    record = {
        'index': index, 'count': count,
        'inventory': [test.id() for test in tests],
        'selected': [test.id() for test in selected],
        'tests_run': result.testsRun, 'skipped': len(result.skipped),
        'successful': result.wasSuccessful(),
        'seconds': round(time.perf_counter()-start, 3),
    }
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(record), encoding='utf-8')
    return record['successful']


def verify(records):
    if not records:
        raise ValueError('No backend shard reports found')
    reference = records[0]
    count, inventory = reference['count'], reference['inventory']
    if count < 1 or not inventory or len(records) != count:
        raise ValueError('Incomplete backend shard reports')
    if sorted(record['index'] for record in records) != list(range(count)):
        raise ValueError('Missing or duplicate backend shard')
    for record in records:
        if record['count'] != count or record['inventory'] != inventory:
            raise ValueError('Backend jobs discovered different test inventories')
        expected = partition(inventory, record['index'], count)
        if record['selected'] != expected or record['tests_run'] != len(expected):
            raise ValueError('Backend shard omitted, duplicated or did not finish tests')
        if record['successful'] is not True:
            raise ValueError('A backend shard failed')
    print(f'Verified all {len(inventory)} tests ran exactly once across {count} jobs; '
          f'{sum(record["skipped"] for record in records)} existing skips.')


def _worker_database_url(url, index):
    """Return a worker-specific URL, refusing production-like databases."""
    if not url:
        return None
    parsed = urlsplit(url.replace('postgresql+asyncpg://', 'postgresql://', 1))
    database = parsed.path.lstrip('/')
    if not database or not re.search(r'(?:^|[_-])(?:test|tests)(?:$|[_-])', database, re.I):
        raise ValueError('Local parallel tests require a disposable database name containing test')
    clone = f'{database}_backend_worker_{index + 1}'
    return urlunsplit((parsed.scheme, parsed.netloc, '/' + clone, parsed.query, parsed.fragment)).replace(
        'postgresql://', 'postgresql+asyncpg://', 1
    )


def _worker_environment(index, database_url):
    environment = os.environ.copy()
    if database_url:
        environment['DATABASE_URL'] = database_url
        for name in ('DATABASE_URL', 'TRACKING_TEST_DATABASE_URL', 'STATISTICS_TEST_DATABASE_URL',
                     'CATALOGUE_TEST_DATABASE_URL', 'GAMES_TEST_DATABASE_URL'):
            if name != 'DATABASE_URL' and environment.get(name):
                environment[name] = database_url
    environment['BACKEND_TEST_WORKER'] = str(index + 1)
    return environment


def provision_database_clones(database_url, workers):
    """Clone a disposable PostgreSQL database once per worker."""
    try:
        import asyncpg
    except ImportError as exc:
        raise RuntimeError('asyncpg is required to provision local parallel databases') from exc
    source = urlsplit(database_url.replace('postgresql+asyncpg://', 'postgresql://', 1))
    admin = urlunsplit((source.scheme, source.netloc, '/postgres', source.query, source.fragment))
    names = [urlsplit(_worker_database_url(database_url, i)).path.lstrip('/') for i in range(workers)]

    async def create():
        connection = await asyncpg.connect(admin)
        try:
            for name in names:
                identifier = '"' + name.replace('"', '""') + '"'
                source_identifier = '"' + source.path.lstrip('/').replace('"', '""') + '"'
                try:
                    await connection.execute(f'CREATE DATABASE {identifier} TEMPLATE {source_identifier}')
                except asyncpg.exceptions.DuplicateDatabaseError:
                    pass
        finally:
            await connection.close()
    asyncio.run(create())
    return names


def _parallel_worker(payload):
    index, count, test_ids, manifest, database_url, inventory = payload
    os.environ.update(_worker_environment(index, database_url))
    selected = [unittest.defaultTestLoader.loadTestsFromName(test_id) for test_id in test_ids]
    start = time.perf_counter()
    result = unittest.TextTestRunner(verbosity=1, durations=30).run(unittest.TestSuite(selected))
    record = {
        'index': index, 'count': count, 'inventory': inventory,
        'selected': test_ids, 'tests_run': result.testsRun, 'skipped': len(result.skipped),
        'successful': result.wasSuccessful(), 'seconds': round(time.perf_counter() - start, 3),
        'failures': [test.id() for test, _ in result.failures + result.errors],
    }
    Path(manifest).parent.mkdir(parents=True, exist_ok=True)
    Path(manifest).write_text(json.dumps(record), encoding='utf-8')
    return record


def run_local_parallel(tests, workers, manifest_dir, database_url=None, pool=None):
    """Run weighted local workers and return their records.

    The caller owns database lifecycle. A configured disposable URL is rewritten
    per worker so callers can provision clones before invoking this function.
    """
    if not tests:
        raise ValueError('No backend tests discovered')
    workers = max(1, min(int(workers), len(tests)))
    if database_url:
        provision_database_clones(database_url, workers)
    inventory = [test.id() for test in tests]
    payloads = []
    for index in range(workers):
        selected = [test.id() for test in partition(tests, index, workers)]
        payloads.append((index, workers, selected, str(Path(manifest_dir) / f'worker-{index}.json'),
                         _worker_database_url(database_url, index) if database_url else None, inventory))
    executor = pool or multiprocessing.get_context('spawn').Pool(workers)
    try:
        records = executor.map(_parallel_worker, payloads)
    finally:
        if pool is None:
            executor.close()
            executor.join()
    records.sort(key=lambda record: record['index'])
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run')
    run.add_argument('--index', type=int, required=True)
    run.add_argument('--count', type=int, required=True)
    run.add_argument('--manifest', type=Path, required=True)
    parallel = commands.add_parser('local-parallel')
    parallel.add_argument('--workers', type=int, default=max(1, min(8, multiprocessing.cpu_count())))
    parallel.add_argument('--manifest-dir', type=Path, default=Path('.backend-ci-parallel'))
    parallel.add_argument('--database-url', default=os.environ.get('STATISTICS_TEST_DATABASE_URL') or
                          os.environ.get('TRACKING_TEST_DATABASE_URL') or os.environ.get('DATABASE_URL'))
    check = commands.add_parser('verify')
    check.add_argument('directory', type=Path)
    args = parser.parse_args(argv)
    if args.command == 'verify':
        verify([json.loads(path.read_text(encoding='utf-8')) for path in sorted(args.directory.glob('*.json'))])
        return 0
    backend = Path(__file__).resolve().parents[1] / 'backend'
    os.chdir(backend)
    sys.path.insert(0, str(backend))
    # Discover/import every module before selecting a shard, preserving the
    # suite's shared fixture configuration and normal import failures.
    discovered = unittest.defaultTestLoader.discover('tests')
    tests = list(flatten(discovered))
    if len(tests) != discovered.countTestCases():
        raise ValueError('Backend discovery lost nested tests')
    if args.command == 'local-parallel':
        records = run_local_parallel(tests, args.workers, args.manifest_dir, args.database_url)
        verify(records)
        total = sum(record['seconds'] for record in records)
        print(f'Local parallel run completed with {len(records)} workers in {total:.3f}s wall-clock accounting.')
        return 0 if all(record['successful'] for record in records) else 1
    return 0 if run_suite(tests, args.index, args.count, args.manifest) else 1


if __name__ == '__main__':
    raise SystemExit(main())
