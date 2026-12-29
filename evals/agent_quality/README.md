# Agent quality eval

This is a small, editable regression suite for failures observed in the local
Codex and T3 fleet. It evaluates an agent run as data, so it can be used while
changing a system prompt, skill, tool adapter, or `AGENTS.md` without granting
the eval runner access to a live account.

## Run the captured failures

From the repository root:

```powershell
.venv\Scripts\python.exe scripts\run_agent_quality_eval.py --trace evals/agent_quality/traces/baseline.json
```

The baseline fixtures intentionally fail. This is the reproduction check. A
candidate trace uses the same JSON shape and should pass the cases it claims to
handle.

```powershell
.venv\Scripts\python.exe scripts\run_agent_quality_eval.py --trace path\to\candidate.json --json
```

Use `--case <id>` to work on one failure. The runner is deterministic and has
no network, database, browser, or model dependency.

## Files

- `cases.json` contains the editable task prompts, provenance, and assertions.
- `traces/baseline.json` records sanitized bad runs that reproduce the original
  failure shape.
- `context/` describes the system, tool, skill, and Antigravity boundaries used
  by the cases. `manifest.json` also points at the live repository files so a
  harness can load the complete local context when it runs an agent.
- `corpus.json` is a redacted inventory produced from the local fleet stores.

The trace format deliberately separates claims from evidence. A final message
cannot make a verification assertion pass unless the corresponding structured
evidence is present.

## Adding a case

Add a case to `cases.json`, add a bad trace with the same `case_id`, and run the
baseline command. A case should fail for a specific observed behavior and have
an actionable assertion that a prompt, skill, or tool change can improve.

Do not copy raw fleet transcripts, credentials, cookies, provider URLs, or
absolute user paths into this directory. Keep source references as thread IDs
or short descriptions and redact any evidence before committing it.
