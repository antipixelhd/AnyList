"""Inventory and repeat-test audit for AnyList's backend and frontend tests.

The inventory is intentionally filesystem based.  It does not import the
application, create a database, or contact a provider, so agents can use it
while planning work and CI can use it as a cheap consistency check.

Examples::

    python scripts/test_inventory.py inventory --output docs/testing/test-inventory.json
    python scripts/test_inventory.py inventory --check docs/testing/test-inventory.json
    python scripts/test_inventory.py sample --target backend/tests/test_title_search.py --repeat 3

``sample`` is opt-in.  It runs the requested test file repeatedly and marks a
sample flaky when the exit status differs between repetitions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from collections import defaultdict
from typing import Iterable


SCHEMA_VERSION = 1
BACKEND_TIMINGS = Path("scripts/backend_ci_timings.json")

AREA_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("search", ("search", "browse", "discovery")),
    ("sync", ("sync", "stremio", "trakt", "plex", "jellyfin", "emby", "kodi", "simkl", "nuvio", "arvio")),
    ("read-model", ("read_model", "read-model", "single_read", "page_context", "statistics", "profile_list")),
    ("provider", ("provider", "tmdb", "tvdb", "mdblist", "steam", "backloggd", "bingebase")),
    ("security", ("security", "auth", "oidc", "credential", "url_validator", "access_log")),
    ("media", ("media", "title", "episode", "season", "history", "rating", "watch")),
    ("games", ("game", "igdb")),
    ("import-export", ("import", "export", "netflix", "yamtrack", "scrob")),
    ("admin-operations", ("admin", "health", "cloud", "production", "preview", "settings")),
)

FRONTEND_COST_RULES = {
    "high": ("ssr", "proxy", "browse", "search", "detail", "sync", "profile", "statistics"),
    "medium": ("gallery", "viewer", "season", "steam", "import", "tracking", "share"),
}


def _root(value: str | Path | None) -> Path:
    root = Path(value or Path.cwd()).resolve()
    if not (root / "backend" / "tests").is_dir():
        raise SystemExit(f"Repository root does not contain backend/tests: {root}")
    return root


def _load_timings(root: Path) -> dict:
    path = root / BACKEND_TIMINGS
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"default": 1.0, "modules": {}, "tests": {}}
    return value if isinstance(value, dict) else {"default": 1.0, "modules": {}, "tests": {}}


def _areas(name: str, kind: str) -> list[str]:
    lowered = name.casefold()
    result = [area for area, needles in AREA_RULES if any(needle in lowered for needle in needles)]
    if kind == "frontend":
        result = [area for area in result if area not in {"provider", "games"}]
    return sorted(set(result or (["frontend"] if kind == "frontend" else ["general"])))


def _frontend_cost(name: str) -> tuple[str, float]:
    lowered = name.casefold()
    if any(token in lowered for token in FRONTEND_COST_RULES["high"]):
        return "high", 2.0
    if any(token in lowered for token in FRONTEND_COST_RULES["medium"]):
        return "medium", 1.25
    return "low", 1.0


def _backend_cost(path: Path, timings: dict) -> tuple[str, float]:
    module = path.stem
    value = timings.get("modules", {}).get(module, timings.get("default", 1.0))
    try:
        estimate = float(value)
    except (TypeError, ValueError):
        estimate = 1.0
    # Historical timing weights are relative units, rather than guaranteed
    # wall-clock seconds.  Keep the raw value for stable shard comparisons.
    return ("high" if estimate >= 3 else "medium" if estimate >= 1.75 else "low", estimate)


def _test_record(root: Path, path: Path, kind: str, timings: dict) -> dict:
    relative = path.relative_to(root).as_posix()
    if kind == "backend":
        cost_class, estimate = _backend_cost(path, timings)
        test_name = f"tests.{path.stem}"
    else:
        cost_class, estimate = _frontend_cost(path.name)
        test_name = relative
    return {
        "id": test_name,
        "path": relative,
        "kind": kind,
        "area": _areas(path.stem, kind),
        "cost_class": cost_class,
        "cost_estimate": estimate,
    }


def _overlap_groups(records: list[dict]) -> list[dict]:
    rules = {
        "search-retrieval": ("search", "browse", "discovery"),
        "sync-and-adapters": ("sync", "provider"),
        "read-model-delivery": ("read-model",),
        "media-state": ("media", "sync"),
    }
    groups = []
    for label, areas in rules.items():
        members = [record["path"] for record in records if set(record["area"]) & set(areas)]
        if len(members) >= 2:
            groups.append({"name": label, "paths": sorted(members)})
    return groups


def _duplicates(records: list[dict]) -> list[dict]:
    by_name: dict[str, list[str]] = defaultdict(list)
    for record in records:
        name = Path(record["path"]).stem
        if name.endswith(".test"):
            name = name[:-5]
        by_name[name].append(record["path"])
    return [
        {"name": name, "paths": sorted(paths)}
        for name, paths in sorted(by_name.items())
        if len(paths) > 1
    ]


def build_inventory(root: Path | str = ".") -> dict:
    """Return a deterministic inventory without importing project modules."""

    root = _root(root)
    timings = _load_timings(root)
    records = [
        *(_test_record(root, path, "backend", timings)
          for path in sorted((root / "backend" / "tests").glob("test_*.py"))),
        *(_test_record(root, path, "frontend", timings)
          for path in sorted((root / "frontend" / "tests").glob("*.test.mjs"))),
    ]
    records.sort(key=lambda record: (record["kind"], record["path"]))
    summaries = {}
    for kind in ("backend", "frontend"):
        subset = [record for record in records if record["kind"] == kind]
        summaries[kind] = {
            "tests": len(subset),
            "cost_estimate": round(sum(record["cost_estimate"] for record in subset), 3),
            "areas": sorted({area for record in subset for area in record["area"]}),
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "source": "filesystem discovery",
        "summary": summaries,
        "tests": records,
        "duplicate_module_names": _duplicates(records),
        "overlap_candidates": _overlap_groups(records),
    }


def _write_or_check(inventory: dict, output: Path | None, check: Path | None) -> int:
    encoded = json.dumps(inventory, indent=2, sort_keys=True) + "\n"
    if check:
        try:
            existing = check.read_text(encoding="utf-8")
        except OSError as error:
            print(f"Cannot read inventory {check}: {error}", file=sys.stderr)
            return 2
        if existing != encoded:
            print(f"Inventory is stale: {check}", file=sys.stderr)
            return 1
        print(f"Inventory is current: {check}")
        return 0
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(encoded, encoding="utf-8")
        print(f"Wrote {len(inventory['tests'])} tests to {output}")
    else:
        print(encoded, end="")
    return 0


def _sample_command(root: Path, target: str) -> tuple[list[str], Path]:
    path = Path(target)
    resolved = path if path.is_absolute() else root / path
    if resolved.exists() and resolved.suffix == ".py":
        rel = resolved.relative_to(root)
        if rel.parts[:2] == ("backend", "tests"):
            return [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", rel.name], root / "backend"
    if resolved.exists() and resolved.suffix == ".mjs":
        return ["node", "--experimental-strip-types", "--test", str(resolved.resolve())], root / "frontend"
    if target.startswith("frontend/") and target.endswith(".test.mjs"):
        return ["node", "--experimental-strip-types", "--test", str((root / target).resolve())], root / "frontend"
    # Dotted backend unittest IDs are accepted for a focused class or method.
    return [sys.executable, "-m", "unittest", target], root / "backend"


def sample(root: Path, targets: Iterable[str], repeat: int) -> dict:
    if repeat < 2:
        raise ValueError("--repeat must be at least 2")
    results = []
    for target in targets:
        command, cwd = _sample_command(root, target)
        runs = []
        for iteration in range(1, repeat + 1):
            started = time.perf_counter()
            process = subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False)
            output = (process.stdout + process.stderr).encode("utf-8", errors="replace")
            runs.append({
                "iteration": iteration,
                "returncode": process.returncode,
                "seconds": round(time.perf_counter() - started, 3),
                "output_sha256": hashlib.sha256(output).hexdigest(),
            })
        codes = [run["returncode"] for run in runs]
        results.append({"target": target, "command": command, "runs": runs,
                        "flaky": len(set(codes)) > 1, "passed": all(code == 0 for code in codes)})
    return {"schema_version": SCHEMA_VERSION, "repeat": repeat, "results": results,
            "flaky_targets": [result["target"] for result in results if result["flaky"]]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)
    inventory = sub.add_parser("inventory")
    inventory.add_argument("--output", type=Path)
    inventory.add_argument("--check", type=Path)
    repeated = sub.add_parser("sample")
    repeated.add_argument("--target", action="append", required=True)
    repeated.add_argument("--repeat", type=int, default=3)
    repeated.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    root = _root(args.root)
    if args.command == "inventory":
        if args.output and args.check:
            parser.error("inventory accepts --output or --check, not both")
        return _write_or_check(build_inventory(root), args.output, args.check)
    report = sample(root, args.target, args.repeat)
    encoded = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")
    return 1 if report["flaky_targets"] or any(not result["passed"] for result in report["results"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
