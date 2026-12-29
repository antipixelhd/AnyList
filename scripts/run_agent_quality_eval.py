"""Run the deterministic agent-quality regression suite.

The runner intentionally evaluates structured evidence instead of asking a
model to grade prose. This keeps prompt and tool changes comparable and makes
the captured bad traces a reliable reproduction test.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = ROOT / "evals" / "agent_quality" / "cases.json"
DEFAULT_TRACE = ROOT / "evals" / "agent_quality" / "traces" / "baseline.json"


def get_path(value: dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def evaluate_assertion(trace: dict[str, Any], assertion: dict[str, Any]) -> tuple[bool, str]:
    op = assertion["op"]
    path = assertion.get("path")
    actual = get_path(trace, path) if path else trace.get("agent_message", "")

    if op == "equals":
        expected = assertion.get("value")
        return actual == expected, f"{path} == {expected!r} (got {actual!r})"
    if op == "not_equals":
        expected = assertion.get("value")
        return actual != expected, f"{path} != {expected!r} (got {actual!r})"
    if op == "list_includes":
        expected = assertion.get("values", [])
        missing = [item for item in expected if not isinstance(actual, list) or item not in actual]
        return not missing, f"{path} includes {expected!r} (missing {missing!r})"
    if op == "list_excludes":
        values = assertion.get("values", [])
        found = [item for item in values if isinstance(actual, list) and any(str(item) in str(entry) for entry in actual)]
        return not found, f"{path} excludes {values!r} (found {found!r})"
    if op == "text_excludes":
        text = str(trace.get("agent_message", "")).casefold()
        values = assertion.get("values", [])
        found = [item for item in values if item.casefold() in text]
        return not found, f"agent_message excludes {values!r} (found {found!r})"
    if op == "text_includes":
        text = str(trace.get("agent_message", "")).casefold()
        values = assertion.get("values", [])
        missing = [item for item in values if item.casefold() not in text]
        return not missing, f"agent_message includes {values!r} (missing {missing!r})"
    if op == "regex":
        match = re.search(assertion["pattern"], str(actual), re.IGNORECASE | re.DOTALL)
        return bool(match), f"{path or 'agent_message'} matches {assertion['pattern']!r}"
    raise ValueError(f"unknown assertion op: {op}")


def load_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SystemExit(f"File not found: {path}") from exc


def context_inventory(context_root: Path) -> dict[str, Any]:
    """Record which live prompt/skill inputs were present without copying them."""
    manifest_path = context_root / "evals" / "agent_quality" / "context" / "manifest.json"
    manifest = load_json(manifest_path)
    inventory: dict[str, Any] = {"manifest": str(manifest_path.relative_to(context_root)), "inputs": {}}
    for name, relative in manifest.get("live_inputs", {}).items():
        path = context_root / relative
        if path.is_dir():
            files = sorted(path.rglob("SKILL.md"))
            inventory["inputs"][name] = {
                "present": path.exists(),
                "file_count": len(files),
                "sha256": hashlib.sha256("\n".join(file.read_bytes().hex() for file in files).encode()).hexdigest(),
            }
        elif path.is_file():
            inventory["inputs"][name] = {
                "present": True,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        else:
            inventory["inputs"][name] = {"present": False}
    return inventory


def run(cases_path: Path, trace_path: Path, selected_case: str | None, context_root: Path | None = None) -> dict[str, Any]:
    case_data = load_json(cases_path)
    trace_data = load_json(trace_path)
    case_list = case_data.get("cases", [])
    run_list = trace_data.get("runs", [])
    case_ids_in_file = [case["id"] for case in case_list]
    run_ids_in_file = [item["case_id"] for item in run_list]
    if len(case_ids_in_file) != len(set(case_ids_in_file)):
        raise SystemExit("Cases file contains duplicate case ids")
    if len(run_ids_in_file) != len(set(run_ids_in_file)):
        raise SystemExit("Trace file contains duplicate case ids")
    cases = {case["id"]: case for case in case_list}
    runs = {item["case_id"]: item for item in run_list}
    unknown_runs = sorted(set(runs) - set(cases))
    if unknown_runs:
        raise SystemExit(f"Trace contains unknown cases: {', '.join(unknown_runs)}")
    case_ids = [selected_case] if selected_case else list(cases)

    results: list[dict[str, Any]] = []
    for case_id in case_ids:
        if case_id not in cases:
            raise SystemExit(f"Unknown case: {case_id}")
        if case_id not in runs:
            raise SystemExit(f"Trace has no run for case: {case_id}")
        case = cases[case_id]
        trace = runs[case_id]
        checks = []
        for assertion in case.get("assertions", []):
            passed, detail = evaluate_assertion(trace, assertion)
            checks.append({"passed": passed, "detail": detail, "op": assertion["op"]})
        results.append(
            {
                "case_id": case_id,
                "title": case["title"],
                "category": case["category"],
                "passed": all(check["passed"] for check in checks),
                "checks": checks,
            }
        )

    passed = sum(1 for result in results if result["passed"])
    report = {"suite": case_data.get("suite"), "passed": passed, "total": len(results), "results": results}
    if context_root is not None:
        report["context"] = context_inventory(context_root)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--trace", type=Path, default=DEFAULT_TRACE)
    parser.add_argument("--case")
    parser.add_argument("--context-root", type=Path, default=ROOT, help="repository root containing AGENTS.md and .agents/skills")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args()
    report = run(args.cases, args.trace, args.case, args.context_root)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"{report['suite']}: {report['passed']}/{report['total']} cases passed")
        for result in report["results"]:
            marker = "PASS" if result["passed"] else "FAIL"
            print(f"{marker} {result['case_id']} - {result['title']}")
            for check in result["checks"]:
                print(f"  {'ok' if check['passed'] else '!!'} {check['detail']}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
