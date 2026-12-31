"""Run the full unittest inventory in isolated CI jobs and verify completeness.

Local tests can still use `python -m unittest discover -s tests` unchanged.
CI uses Python 3.13 and the same discovery, fixtures, migrations and skip rules.
"""
import argparse
import html
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path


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
    # Keep every TestCase class together.  unittest runs class fixtures when the
    # class boundary changes, so scattering methods across shards repeats
    # setUpClass/tearDownClass and can make database-backed shards much slower.
    # Grouping retains the measured-cost bin packing while preserving fixture
    # lifetime semantics.  The original position keeps discovery order stable.
    class_members = {}
    for position, test in enumerate(tests):
        test_id = test if isinstance(test, str) else test.id()
        parts = test_id.rsplit('.', 1)
        class_key = parts[0] if len(parts) == 2 else test_id
        class_members.setdefault(class_key, []).append((position, test))
    groups = {}
    for class_key, members in class_members.items():
        # Large or DB-heavy classes commonly use per-test async fixtures and
        # otherwise strand an entire shard worker. Keep small cheap fixture
        # classes intact, but fan out classes with enough tests or measured
        # weight to skew a shard or worker.
        group_weight = sum(_test_weight(test, timings) for _, test in members)
        if len(members) > 8 or group_weight > 10.0:
            for position, test in members:
                groups[f'{class_key}.{position}'] = [(position, test)]
        else:
            groups[class_key] = members
    weighted_groups = sorted(
        groups.values(),
        key=lambda group: (
            -sum(_test_weight(test, timings) for _, test in group),
            group[0][0],
        ),
    )
    for group in weighted_groups:
        target = min(range(count), key=lambda shard: (loads[shard], shard))
        bins[target].extend(group)
        loads[target] += sum(_test_weight(test, timings) for _, test in group)
    for bucket in bins:
        bucket.sort(key=lambda item: item[0])
    return [test for _, test in bins[index]]


def _discover():
    backend = Path(__file__).resolve().parents[1] / 'backend'
    os.chdir(backend)
    sys.path.insert(0, str(backend))
    discovered = unittest.defaultTestLoader.discover('tests')
    tests = list(flatten(discovered))
    if len(tests) != discovered.countTestCases():
        raise ValueError('Backend discovery lost nested tests')
    return tests


def _run_selected(selected, *, runner=None):
    start = time.perf_counter()
    result = (runner or unittest.TextTestRunner(verbosity=1, durations=30)).run(
        unittest.TestSuite(selected)
    )
    return result, round(time.perf_counter() - start, 3)


def _write_record(record, manifest):
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(record), encoding='utf-8')


def _failure(kind, test, detail):
    # A multiline assertion can end with a diff rather than the exception.
    lines = detail.strip().splitlines()
    message = next((line for line in reversed(lines) if line.startswith('AssertionError:')),
                   lines[-1] if lines else '')
    return {'kind': kind, 'test': test, 'message': message, 'traceback': detail}


def _result_record(result, seconds):
    failures = [
        _failure(kind, test.id(), detail)
        for kind, entries in [('FAIL', result.failures), ('ERROR', result.errors)]
        for test, detail in entries
    ]
    failures.extend(_failure('UNEXPECTED SUCCESS', test.id(), '') for test in result.unexpectedSuccesses)
    return {'tests_run': result.testsRun, 'skipped': len(result.skipped),
            'successful': result.wasSuccessful(), 'seconds': seconds, 'failures': failures}


def _worker_error(detail):
    return {'tests_run': 0, 'skipped': 0, 'successful': False, 'seconds': 0,
            'failures': [_failure('WORKER ERROR', None, detail)]}


def _save_shard(tests, selected, records, manifest, index, count):
    failures = [
        dict(failure, worker=worker)
        for worker, record in enumerate(records, 1)
        for failure in record['failures']
    ]
    record = {
        'index': index, 'count': count, 'inventory': [test.id() for test in tests],
        'selected': [test.id() for test in selected],
        'tests_run': sum(item['tests_run'] for item in records),
        'skipped': sum(item['skipped'] for item in records),
        'successful': all(item['successful'] for item in records),
        'seconds': max(item['seconds'] for item in records), 'failures': failures,
    }
    _write_record(record, manifest)
    if failures:
        _report_failures([record])
    return record['successful']


def _report_failures(records, *, job_summary=False):
    lines = []
    for record in records:
        for failure in record['failures']:
            location = f"shard {record['index'] + 1}/{record['count']} worker {failure['worker']}"
            message = failure['message']
            test = ' '.join((failure['test'] or '').splitlines())
            lines.append(f"{location} {failure['kind']} {test} {message[:500]}".rstrip())
    if not lines:
        return
    # Keep the combined job tail useful even when PostgreSQL floods the shard logs.
    body = '\n'.join(lines[:40])[:12000]
    if len(body.splitlines()) < len(lines) or len(body) == 12000:
        body += '\n… See shard artifacts for all failures.'
    title = f'Backend failures ({len(lines)}) — full tracebacks in backend-tests-* JSON artifacts'
    print(f'{title}\n{body}', flush=True)
    if job_summary and os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
            summary.write(f'### {title}\n\n<pre>{html.escape(body)}</pre>\n')


def _database_url_for_worker(url, name):
    if not url:
        return url
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, '/' + name, parts.query, parts.fragment))


def _clone_databases(workers):
    urls = [os.environ.get(name) for name in ('DATABASE_URL', 'TRACKING_TEST_DATABASE_URL')]
    source = next((url for url in urls if url and 'postgres' in url), None)
    if not source:
        return []
    import asyncio
    import asyncpg
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(source.replace('+asyncpg', ''))
    maintenance = urlunsplit((parts.scheme, parts.netloc, '/postgres', parts.query, parts.fragment))
    source_name = parts.path.rsplit('/', 1)[-1]
    names = [f'{source_name}_w{i}' for i in range(workers)]

    async def clone():
        conn = await asyncpg.connect(maintenance)
        try:
            # Tune the disposable test PostgreSQL container for throughput
            # (eliminating WAL fsync, checkpoint storms, and autovacuum overhead).
            for setting in (
                "ALTER SYSTEM SET fsync = off",
                "ALTER SYSTEM SET full_page_writes = off",
                "ALTER SYSTEM SET synchronous_commit = off",
                "ALTER SYSTEM SET autovacuum = off",
                "ALTER SYSTEM SET checkpoint_timeout = '1h'",
                "ALTER SYSTEM SET max_wal_size = '2GB'",
            ):
                try:
                    await conn.execute(setting)
                except Exception:
                    break
            else:
                try:
                    await conn.execute('SELECT pg_reload_conf()')
                except Exception:
                    pass
            await conn.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()', source_name)
            for name in names:
                await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                await conn.execute(f'CREATE DATABASE "{name}" TEMPLATE "{source_name}"')
        finally:
            await conn.close()
    asyncio.run(clone())
    return names


def _drop_databases(db_names):
    if not db_names:
        return
    try:
        import asyncio
        import asyncpg
        from urllib.parse import urlsplit, urlunsplit
        source = next(url for url in (os.environ.get('DATABASE_URL'), os.environ.get('TRACKING_TEST_DATABASE_URL')) if url and 'postgres' in url)
        parts = urlsplit(source.replace('+asyncpg', ''))
        maintenance = urlunsplit((parts.scheme, parts.netloc, '/postgres', parts.query, parts.fragment))
        async def drop():
            conn = await asyncpg.connect(maintenance)
            try:
                for name in db_names:
                    await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            finally:
                await conn.close()
        asyncio.run(drop())
    except Exception as exc:
        print(f'Warning: could not drop worker databases: {exc}', file=sys.stderr)


def _run_parallel(tests, selected, workers, manifest, index, count):
    chunks = [partition(selected, i, workers) for i in range(workers)]
    db_names = _clone_databases(workers)
    records = []
    try:
        with tempfile.TemporaryDirectory(prefix='backend-ci-') as tmp:
            processes = []
            for i, chunk in enumerate(chunks):
                ids_path = Path(tmp) / f'ids-{i}.json'
                out_path = Path(tmp) / f'result-{i}.json'
                ids_path.write_text(json.dumps([test.id() for test in chunk]), encoding='utf-8')
                env = os.environ.copy()
                backend_path = str(Path(__file__).resolve().parents[1] / 'backend')
                env['PYTHONPATH'] = backend_path + os.pathsep + env.get('PYTHONPATH', '')
                if db_names:
                    for variable in ('DATABASE_URL', 'TRACKING_TEST_DATABASE_URL', 'STATISTICS_TEST_DATABASE_URL'):
                        if env.get(variable):
                            env[variable] = _database_url_for_worker(env[variable], db_names[i])
                processes.append((subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'worker', '--ids', str(ids_path), '--manifest', str(out_path)], env=env), out_path))
            for process, out_path in processes:
                status = process.wait()
                try:
                    record = json.loads(out_path.read_text(encoding='utf-8'))
                except (OSError, json.JSONDecodeError) as exc:
                    record = _worker_error(f'Exit {status}, unreadable worker report: {exc}')
                if status and record['successful']:
                    record = _worker_error(f'Worker exited with status {status} after reporting success')
                records.append(record)
    finally:
        _drop_databases(db_names)
    return _save_shard(tests, selected, records, manifest, index, count)


def run_suite(tests, index, count, manifest, runner=None, workers=1):
    if not tests:
        raise ValueError('No backend tests discovered')
    selected = partition(tests, index, count)
    print(f'Backend shard {index+1}/{count}: {len(selected)} of {len(tests)} tests', flush=True)
    if workers > 1 and runner is None:
        return _run_parallel(tests, selected, workers, manifest, index, count)
    result, seconds = _run_selected(selected, runner=runner)
    return _save_shard(tests, selected, [_result_record(result, seconds)], manifest, index, count)


def run_worker(ids_path, manifest):
    discovered = _discover()
    wanted = json.loads(ids_path.read_text(encoding='utf-8'))
    by_id = {test.id(): test for test in discovered}
    selected = []
    missing = []
    for test_id in wanted:
        test = by_id.get(test_id)
        if test is None:
            matches = [candidate for candidate in discovered if candidate.id().endswith(test_id)]
            test = matches[0] if len(matches) == 1 else None
        if test is None:
            missing.append(test_id)
        else:
            selected.append(test)
    if missing:
        failed = [test for test in discovered if isinstance(test, unittest.loader._FailedTest)]
        details = [repr(getattr(test, '_exception', None)) for test in failed[:3]]
        sample = [test.id() for test in discovered[:5]]
        raise ValueError(f'Worker test inventory mismatch: {missing[:5]} failed_imports={details} discovered_sample={sample}')
    result, seconds = _run_selected(selected)
    _write_record(_result_record(result, seconds), manifest)
    return result.wasSuccessful()


def verify(records):
    _report_failures(records, job_summary=True)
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run')
    run.add_argument('--index', type=int, required=True)
    run.add_argument('--count', type=int, required=True)
    run.add_argument('--manifest', type=Path, required=True)
    run.add_argument('--workers', type=int, default=1)
    worker = commands.add_parser('worker')
    worker.add_argument('--ids', type=Path, required=True)
    worker.add_argument('--manifest', type=Path, required=True)
    check = commands.add_parser('verify')
    check.add_argument('directory', type=Path)
    args = parser.parse_args(argv)
    if args.command == 'verify':
        verify([json.loads(path.read_text(encoding='utf-8')) for path in sorted(args.directory.glob('*.json'))])
        return 0
    if args.command == 'worker':
        try:
            return 0 if run_worker(args.ids, args.manifest) else 1
        except Exception:
            _write_record(_worker_error(traceback.format_exc()), args.manifest)
            raise
    tests = _discover()
    return 0 if run_suite(tests, args.index, args.count, args.manifest, workers=max(1, args.workers)) else 1


if __name__ == '__main__':
    raise SystemExit(main())
