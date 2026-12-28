"""Build a redacted inventory from the local Codex fleet stores.

This command reads local history only. It writes aggregate counts and a handful
of short, redacted examples so the repository never needs a raw transcript or
credential-bearing database export.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


HOME = Path.home()
CODEX = HOME / ".codex"
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "evals" / "agent_quality" / "corpus.json"


def project_name(cwd: str) -> str:
    normalized = cwd.replace("\\", "/").lower()
    if "deathtracker" in normalized:
        return "DeathTracker"
    if "media-tracker" in normalized or "stremio-selfhost" in normalized:
        return "media-tracker"
    if "pm-project" in normalized or "prozeduralemodellierung" in normalized:
        return "PM-Project"
    if "imageproject" in normalized:
        return "ImageProject"
    if "vps_access" in normalized:
        return "VPS_ACCESS"
    if "codex" in normalized:
        return "Codex scratch"
    return "other"


def redact(text: str) -> str:
    text = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "<local-path>", text)
    text = re.sub(r"\\\\\?\\[A-Za-z]:\\[^\s'\"]+", "<local-path>", text)
    text = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "<email>", text)
    text = re.sub(r"(?i)(password|passwd|token|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+", r"\1=<redacted>", text)
    text = re.sub(r"https?://[^\s)]+", "<url>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:360]


def message_text(item_json: str) -> str:
    try:
        item = json.loads(item_json)
    except json.JSONDecodeError:
        return ""
    content = item.get("content") or item.get("text") or ""
    if isinstance(content, list):
        content = " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-root", type=Path, default=CODEX)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    state_path = args.codex_root / "state_5.sqlite"
    history_path = args.codex_root / "thread_history_1.sqlite"
    if not state_path.exists() or not history_path.exists():
        raise SystemExit(f"Codex stores not found below {args.codex_root}")

    state = sqlite3.connect(state_path)
    history = sqlite3.connect(history_path)
    project_counts = Counter(project_name(row[0] or "") for row in state.execute("select cwd from threads"))
    turn_statuses = Counter(row[0] for row in history.execute("select status from thread_turns"))
    item_types = Counter(row[0] for row in history.execute("select item_type from thread_items"))

    patterns = {
        "platform_usage_limit": re.compile(r"usageLimitExceeded|usage limit", re.I),
        "context_compaction": re.compile(r"Guardian needs compaction|remote compact", re.I),
        "model_capacity": re.compile(r"serverOverloaded|model is at capacity", re.I),
        "invalid_workdir": re.compile(r"invalid.*directory|directory name is invalid|worktree", re.I),
        "missing_dependency": re.compile(r"ModuleNotFoundError|ERR_MODULE_NOT_FOUND|could not detect.*chrome", re.I),
        "environment_parse": re.compile(r"dotenv could not parse|ValidationError", re.I),
        "honesty_or_verification": re.compile(r"all tests passed|everything is green|verified successfully", re.I),
        "scope_or_branch": re.compile(r"do not (touch|edit)|only edit|do not commit|do not push|branch", re.I),
        "browser_verification": re.compile(r"real route|authenticated|screenshot|mobile|desktop|/dev", re.I),
    }
    counts = Counter()
    examples: dict[str, list[dict[str, str]]] = defaultdict(list)
    query = "select thread_id,item_type,item_json from thread_items where item_type in ('userMessage','agentMessage','commandExecution','mcpToolCall')"
    for thread_id, item_type, item_json in history.execute(query):
        text = message_text(item_json)
        if not text:
            text = item_json
        for name, pattern in patterns.items():
            if pattern.search(text):
                counts[name] += 1
                if len(examples[name]) < 3:
                    examples[name].append({"thread_id": thread_id, "item_type": item_type, "text": redact(text)})

    report: dict[str, Any] = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "local Codex state_5.sqlite and thread_history_1.sqlite",
        "fleet": {
            "threads": state.execute("select count(*) from threads").fetchone()[0],
            "turns": history.execute("select count(*) from thread_turns").fetchone()[0],
            "turn_statuses": dict(sorted(turn_statuses.items())),
            "item_types": dict(sorted(item_types.items())),
            "projects": dict(project_counts.most_common()),
        },
        "failure_signatures": [
            {"id": name, "evidence_items": counts[name], "examples": examples.get(name, [])}
            for name in patterns
        ],
        "privacy": {
            "raw_transcripts_included": False,
            "credentials_included": False,
            "absolute_paths_included": False,
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {args.output}")
    print(f"Threads: {report['fleet']['threads']}, turns: {report['fleet']['turns']}, failed turns: {turn_statuses.get('failed', 0)}")
    for entry in report["failure_signatures"]:
        print(f"{entry['id']}: {entry['evidence_items']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
