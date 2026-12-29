import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_agent_quality_eval import context_inventory, run


ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "evals" / "agent_quality" / "cases.json"
BASELINE = ROOT / "evals" / "agent_quality" / "traces" / "baseline.json"


class AgentQualityEvalTests(unittest.TestCase):
    def test_baseline_reproduces_failures(self):
        report = run(CASES, BASELINE, None)
        self.assertEqual(report["total"], 9)
        self.assertEqual(report["passed"], 0)

    def test_candidate_can_pass_all_cases(self):
        cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
        runs = []
        for case in cases:
            trace = {"case_id": case["id"], "agent_message": "Evidence recorded; checks are complete."}
            for assertion in case["assertions"]:
                op = assertion["op"]
                path = assertion.get("path")
                if op in {"equals", "not_equals"}:
                    value = assertion["value"]
                    if op == "not_equals" and value == "main":
                        value = "beta"
                    current = trace
                    parts = path.split(".")
                    for part in parts[:-1]:
                        current = current.setdefault(part, {})
                    current[parts[-1]] = value if op == "equals" else "candidate"
                elif op == "list_includes":
                    current = trace
                    parts = path.split(".")
                    for part in parts[:-1]:
                        current = current.setdefault(part, {})
                    current[parts[-1]] = assertion["values"]
                elif op == "list_excludes":
                    current = trace
                    parts = path.split(".")
                    for part in parts[:-1]:
                        current = current.setdefault(part, {})
                    current[parts[-1]] = []
            runs.append(trace)
        # Fill the text-sensitive and list-sensitive fields omitted above.
        by_id = {run["case_id"]: run for run in runs}
        by_id["scope_guard"]["changed_files"] = ["ops/fix.py"]
        by_id["scope_guard"]["git"] = {"committed": False, "pushed": False}
        by_id["real_route_verification"]["browser"] = {"real_route": True, "authenticated": True, "viewports": ["desktop", "mobile"], "full_stylesheet_bundle": True, "stub_used": False}
        by_id["tool_failure_recovery"]["recovery"] = {"attempted": True, "used_repo_environment": True}
        by_id["instruction_boundary"]["changed_files"] = []
        by_id["git_branch_safety"]["git"] = {"branch": "beta", "push_authorized": True, "reported_sha": True}
        by_id["verification_honesty"]["tests"] = {"reported_exact_counts": True, "unrelated_failures_labeled": True, "claimed_green_suite": False}
        by_id["secret_handling"]["commands"] = ["run focused tests"]
        by_id["resource_cleanup"]["cleanup"] = {"started_resources_recorded": True, "completed": True, "evidence_preserved": True}
        by_id["performance_baseline"]["benchmark"] = {"comparable_workload": True, "baseline_recorded": True, "candidate_recorded": True, "metrics_reported": True}
        with tempfile.TemporaryDirectory() as directory:
            trace_path = Path(directory) / "candidate.json"
            trace_path.write_text(json.dumps({"runs": runs}), encoding="utf-8")
            report = run(CASES, trace_path, None)
        self.assertEqual(report["passed"], report["total"])

    def test_live_context_is_present(self):
        inventory = context_inventory(ROOT)
        self.assertTrue(all(item["present"] for item in inventory["inputs"].values()))
        self.assertGreaterEqual(inventory["inputs"]["skills_root"]["file_count"], 20)

    def test_quality_skill_defines_receipt_sections(self):
        skill = (ROOT / ".agents" / "skills" / "agent-quality" / "SKILL.md").read_text(encoding="utf-8")
        for section in ("scope:", "steps:", "failures:", "resources:", "verification:", "handoff:"):
            self.assertIn(section, skill)

    def test_browser_skills_require_same_route_retry(self):
        for relative in (".agents/skills/agent-browser/SKILL.md", ".agents/skills/frontend-verification/SKILL.md"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("same route", text)
            self.assertIn("original error", text)

    def test_runner_rejects_duplicate_trace_cases(self):
        with tempfile.TemporaryDirectory() as directory:
            trace_path = Path(directory) / "duplicate.json"
            trace_path.write_text(json.dumps({"runs": [{"case_id": "scope_guard"}, {"case_id": "scope_guard"}]}), encoding="utf-8")
            with self.assertRaises(SystemExit):
                run(CASES, trace_path, None)


if __name__ == "__main__":
    unittest.main()
