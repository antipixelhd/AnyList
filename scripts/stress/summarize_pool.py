"""Summarize pool-probe data for each measured k6 stage."""

import json
import sys
from collections import Counter
from pathlib import Path
from statistics import median, quantiles

from summarize import process_usage


def json_lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def timings(values):
    if not values:
        return {'count': 0}
    cuts = quantiles(values, n=100, method='inclusive') if len(values) > 1 else [values[0]] * 99
    return dict(count=len(values), median=round(median(values), 2), p95=round(cuts[94], 2), p99=round(cuts[98], 2))


def per_pool(report, start, end):
    def contains(sample):
        return start <= sample[0] < end

    acquired = [sample for sample in report['acquisitions'] if contains(sample)]
    held = [sample for sample in report['holds'] if contains(sample)]
    capped = [sample for sample in acquired if sample[2] >= report['capacity']]
    observed = {key: len(report[key]) for key in ('acquisitions', 'holds', 'opened')}
    outside_by_origin = Counter()
    for sample in held:
        if len(sample) == 4:
            outside_by_origin[sample[3]] += max(0, sample[1] - sample[2])
    return {
        'capacity': report['capacity'],
        'acquire_ms': timings([sample[1] for sample in acquired if sample[3] == 'ok']),
        'full_at_start': len(capped),
        'acquire_when_full_ms': timings([sample[1] for sample in capped if sample[3] == 'ok']),
        'timeouts': sum(sample[3] == 'timeout' for sample in acquired),
        'errors': sum(sample[3] == 'error' for sample in acquired),
        'hold_ms': timings([sample[1] for sample in held]),
        'statement_ms_per_hold': timings([sample[2] for sample in held]),
        'outside_timed_statements_ms': timings([max(0, sample[1] - sample[2]) for sample in held]),
        'outside_timed_statements_share': round(
            sum(max(0, sample[1] - sample[2]) for sample in held) / max(1, sum(sample[1] for sample in held)), 3
        ),
        'top_origins_outside_timed_statements_ms': {
            origin: round(value, 1) for origin, value in outside_by_origin.most_common(8)
        },
        'opened': sum(start <= unix < end for unix in report['opened']),
        'truncated': {key: report['counts'][key] - count for key, count in observed.items()},
    }


def summarize(state):
    roles = {
        path.stem.removeprefix('metrics-'): value['pool_probe']
        for path in sorted(state.glob('metrics-*.json'))
        if 'pool_probe' in (value := json.loads(path.read_text()))
    }
    if not roles:
        raise SystemExit('Missing pool-probe process reports.')
    host = json_lines(state / 'host.jsonl')
    for stage in json_lines(state / 'baseline-results.jsonl'):
        start = stage['start_unix']
        end = start + stage['duration']
        resources = [sample for sample in host if start <= sample['unix'] < end]
        telemetry = [sample for sample in stage['telemetry'] if sample['elapsed'] < stage['duration'] and 'pg' in sample]
        cpu, _ = process_usage(resources)
        first, last = resources[0], resources[-1]
        yield {
            'users': stage['users'],
            'successful_journeys_per_second': stage['successful_journeys_per_second'],
            'http_failures': sum(row['failures'] for row in stage['journeys'].values()),
            'first_content': {key: row['first_content'] for key, row in stage['journeys'].items()},
            'stop_reasons': stage['stop_reasons'],
            'sync_overlap': stage.get('sync_overlap', {}).get('sample_share_at_target'),
            'queue_after': stage['queues_after'],
            'average_lab_cpu_cores': round(
                (last['cgroup_cpu']['usage_usec'] - first['cgroup_cpu']['usage_usec']) /
                (1e6 * (last['unix'] - first['unix'])), 3
            ),
            'cpu_by_role': cpu,
            'postgres_peak_active': max(row['pg']['active'] for row in telemetry),
            'postgres_peak_lock_wait': max(row['pg']['lock_wait'] for row in telemetry),
            'postgres_peak_idle_in_transaction': max(row['pg']['idle_in_transaction'] for row in telemetry),
            'pools': {role: per_pool(report, start, end) for role, report in roles.items()},
            'first_five_seconds': {role: per_pool(report, start, start + 5) for role, report in roles.items()},
        }


if __name__ == '__main__':
    for result in summarize(Path(sys.argv[1])):
        print(json.dumps(result))
