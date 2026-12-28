#!/usr/bin/env python3
"""Concurrent stress-test & RAM-budget telemetry harness for AnyList.

Drives realistic mixed read traffic (search, browse, browse sections, game
browse, studios, people, titles, stats) at configurable concurrency and
duration, reporting per-endpoint latency percentiles (p50/p95/p99), throughput
(req/s), error count, and optional ``/admin/maintenance/ram-budget`` telemetry
(utilization, compression ratio, hit rates, push invalidations, and soft-budget
warnings).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import time

import httpx

DEFAULT_ROUTES: list[tuple[str, str]] = [
    ("browse_movie_search", "/tracking/browse?media_type=movie&q={q}"),
    ("browse_series_search", "/tracking/browse?media_type=series&q={q}"),
    ("games_search", "/tracking/games/browse?q={q}"),
    ("browse_sections_movie", "/tracking/browse/sections?media_type=movie"),
    ("browse_sections_series", "/tracking/browse/sections?media_type=series"),
    ("studio_detail", "/tracking/contributors/studio/tmdb:{studio}?include_tab_snapshot=true&category_candidates=true"),
    ("person_detail", "/tracking/contributors/person/tmdb:{person}?include_tab_snapshot=true&category_candidates=true"),
]

DEFAULT_TERMS = [
    "star", "matrix", "game", "dark", "mario", "zelda", "ring", "war",
    "love", "night", "dragon", "final", "world", "last", "black", "red",
    "space", "time", "dead", "soul", "king", "fire", "moon", "shadow",
    "blue", "iron", "lost", "city", "hero", "blood", "light", "wild",
]
DEFAULT_STUDIOS = [2, 420, 33, 34, 174, 4, 7505, 5, 25, 429]
DEFAULT_PEOPLE = [6103, 500, 287, 31, 6193, 192, 2231, 1892, 85, 6384]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


async def _fetch_ram_telemetry(client: httpx.AsyncClient, base_url: str, admin_token: str | None) -> dict | None:
    if not admin_token:
        return None
    try:
        resp = await client.get(
            f"{base_url.rstrip('/')}/admin/maintenance/ram-budget",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=10.0,
        )
        if resp.status_code == 200:
            return resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    return None


async def run_stress(
    *,
    base_url: str,
    concurrency: int,
    duration_seconds: float,
    unique_terms: int,
    admin_token: str | None,
) -> dict:
    terms = list(DEFAULT_TERMS)
    while len(terms) < unique_terms:
        terms.append(f"{DEFAULT_TERMS[len(terms) % len(DEFAULT_TERMS)]} {len(terms) // len(DEFAULT_TERMS)}")
    terms = terms[:unique_terms]

    latencies_by_route: dict[str, list[float]] = {}
    errors_by_route: dict[str, int] = {}
    total_requests = 0
    total_errors = 0

    limits = httpx.Limits(max_connections=max(32, concurrency * 2), max_keepalive_connections=max(16, concurrency))
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(15.0)) as client:
        before_telemetry = await _fetch_ram_telemetry(client, base_url, admin_token)
        deadline = time.monotonic() + duration_seconds
        started = time.monotonic()

        async def worker(worker_id: int) -> None:
            nonlocal total_requests, total_errors
            rng = random.Random(1000 + worker_id)
            while time.monotonic() < deadline:
                label, template = rng.choice(DEFAULT_ROUTES)
                path = template.format(
                    q=rng.choice(terms),
                    studio=rng.choice(DEFAULT_STUDIOS),
                    person=rng.choice(DEFAULT_PEOPLE),
                )
                url = f"{base_url.rstrip('/')}{path}"
                t0 = time.perf_counter()
                try:
                    resp = await client.get(url)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    total_requests += 1
                    if resp.status_code >= 400:
                        total_errors += 1
                        errors_by_route[label] = errors_by_route.get(label, 0) + 1
                    else:
                        latencies_by_route.setdefault(label, []).append(elapsed_ms)
                except (httpx.HTTPError, ValueError):
                    total_requests += 1
                    total_errors += 1
                    errors_by_route[label] = errors_by_route.get(label, 0) + 1

        await asyncio.gather(*(worker(i) for i in range(concurrency)))
        elapsed_total = max(0.001, time.monotonic() - started)
        after_telemetry = await _fetch_ram_telemetry(client, base_url, admin_token)

    summary_routes = {}
    all_latencies: list[float] = []
    for label in sorted(set(latencies_by_route) | set(errors_by_route)):
        vals = latencies_by_route.get(label, [])
        all_latencies.extend(vals)
        summary_routes[label] = {
            "count": len(vals),
            "errors": errors_by_route.get(label, 0),
            "p50_ms": round(statistics.median(vals), 2) if vals else 0.0,
            "p95_ms": round(_percentile(vals, 95), 2) if vals else 0.0,
            "p99_ms": round(_percentile(vals, 99), 2) if vals else 0.0,
            "max_ms": round(max(vals), 2) if vals else 0.0,
        }

    return {
        "base_url": base_url,
        "concurrency": concurrency,
        "duration_seconds": round(elapsed_total, 2),
        "total_requests": total_requests,
        "total_errors": total_errors,
        "rps": round(total_requests / elapsed_total, 1),
        "overall_p50_ms": round(statistics.median(all_latencies), 2) if all_latencies else 0.0,
        "overall_p95_ms": round(_percentile(all_latencies, 95), 2) if all_latencies else 0.0,
        "overall_p99_ms": round(_percentile(all_latencies, 99), 2) if all_latencies else 0.0,
        "routes": summary_routes,
        "telemetry_before": before_telemetry,
        "telemetry_after": after_telemetry,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stress-test AnyList RAM caches and read models.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8101", help="Target backend base URL.")
    parser.add_argument("--concurrency", type=int, default=16, help="Concurrent async workers (default: 16).")
    parser.add_argument("--duration", type=float, default=15.0, help="Test duration in seconds (default: 15).")
    parser.add_argument("--unique-terms", type=int, default=32, help="Distinct search terms to cycle through.")
    parser.add_argument("--admin-token", default=None, help="Optional admin Bearer token for /admin/maintenance/ram-budget.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit raw JSON report.")
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_stress(
            base_url=args.base_url,
            concurrency=args.concurrency,
            duration_seconds=args.duration,
            unique_terms=args.unique_terms,
            admin_token=args.admin_token,
        )
    )
    if args.as_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        print(
            f"STRESS {report['base_url']} conc={report['concurrency']} dur={report['duration_seconds']}s "
            f"reqs={report['total_requests']} errs={report['total_errors']} rps={report['rps']} "
            f"p50={report['overall_p50_ms']}ms p95={report['overall_p95_ms']}ms p99={report['overall_p99_ms']}ms"
        )
        for label, row in report["routes"].items():
            print(
                f"  {label:24s} n={row['count']:4d} err={row['errors']} "
                f"p50={row['p50_ms']:6.2f}ms p95={row['p95_ms']:6.2f}ms p99={row['p99_ms']:6.2f}ms"
            )
        if report["telemetry_after"]:
            rb = report["telemetry_after"]["ram_budget"]
            rml = report["telemetry_after"].get("read_model_listener") or {}
            print(
                f"  RAM: used={rb['total_used_mb']}MB / soft={rb['effective_soft_budget_mb']}MB "
                f"ratio={rb['utilization_ratio']} comp={rb['overall_compression_ratio']}x "
                f"hit_rate={rb['overall_hit_rate']} warnings={len(rb['recent_warnings'])} "
                f"push_zero_sql_hits={rml.get('zero_sql_hits', 0)}"
            )
    return 0 if report["total_errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
