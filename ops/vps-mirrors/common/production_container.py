"""Resolve the production application container selected by the slot protocol."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

SLOT_FILE = Path(os.environ.get("ANYLIST_PRODUCTION_SLOT_FILE", "/opt/anylist/slots/active"))


def _candidates(slot: str) -> list[str]:
    names = [f"anylist-{slot}-1"]
    # The blue compose service historically used the app service name.
    if slot == "blue":
        names.append("anylist-app-1")
    return names


def resolve_production_container() -> str:
    """Return the healthy container selected by the production slot file.

    A missing or ambiguous slot is an operational error. Falling back to an
    arbitrary running container could read a staging or draining deployment.
    """
    try:
        slot = SLOT_FILE.read_text(encoding="utf-8").strip().lower()
    except OSError as exc:
        raise RuntimeError(f"production slot file unavailable: {SLOT_FILE}") from exc
    if slot not in {"blue", "green"}:
        raise RuntimeError(f"invalid production slot: {slot!r}")
    for name in _candidates(slot):
        probe = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}", name],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if probe.returncode:
            continue
        state = probe.stdout.strip().split()
        if state and state[0] == "true" and (len(state) == 1 or state[1] in {"healthy", "none"}):
            return name
    raise RuntimeError(f"active production container is unavailable for slot {slot}")


__all__ = ["resolve_production_container"]
